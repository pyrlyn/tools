#!/usr/bin/env python3
"""Unified edit-revert benchmark: every variant, same scenarios, same metrics, one score.

Per step it runs `cargo test --message-format=json-render-diagnostics` and records
- wall time of the step (cargo + test run),
- units cargo actually compiled (`compiler-artifact` messages with `fresh: false`; a D restore is fresh),
- tests passed / failed (libtest summary lines),
- SHA-256 of every test executable cargo reports, compared per content state with the first
  build of that state (binary identity after a rollback),
- total size = target/ + generation store, counted once per inode (hard links shared between
  target/ and the store are not double counted), plus each part alone.

Scenarios
  toggle        81 tests in ONE test binary (run_toggle_bench.write_manytests); cycle = edit(B), revert(A)
  ws            3-crate workspace (run_bench.write_fixture); cycle = state2, revert to state1
  toggle_noise  toggle plus a unique edit N_k and a revert to A per cycle (new generations every cycle)
  ws_noise      ws plus a unique state per cycle

Score (lower is better) = (peak_total / baseline_peak_total) * (mean_cycle_s / baseline_mean_cycle_s)
on the same scenario; baseline variant = `stock` (stock cargo 1.100, default profile, = d_stock).
Valid only if every step passed its tests and every rollback gave byte-identical test binaries.

Usage: claude_bench.py run <variant> <scenario> [cycles]
       claude_bench.py score            (rewrites the summary CSV with scores)
       claude_bench.py list
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import run_bench as rb
import run_toggle_bench as rt

CYCLES = 20
BYTES_PER_BLOCK = 512
SOFT_BAR_BYTES = 100_000_000
BASELINE_VARIANT = "stock"
EXP = rb.EXP_ROOT
TMP_DIR = EXP / "tmp"
FIXTURES = EXP / "claude-fixtures"
TARGETS = EXP / "claude-targets"
STORES = EXP / "claude-stores"
LOGS = EXP / "claude-logs"
CARGO_D_BIN = EXP / "cargo-d-bin"
CARGO_STOCK = CARGO_D_BIN / "cargo-stock"
CARGO_PATCHED = CARGO_D_BIN / "cargo-patched"
CARGO_CLAUDE = EXP / "claude-bin" / "cargo-d2"
CARGO_CLAUDE_REL = EXP / "claude-bin" / "cargo-d2-release"
CARGO_NIGHTLY_D2 = EXP / "claude-bin" / "cargo-d2-nightly"
RUSTUP_CARGO = rb.HOME / ".cargo" / "bin" / "cargo"
DRIVER = EXP / "driver-target" / "release" / "rustc-slim-driver"
TOOLCHAINS = rb.HOME / ".rustup" / "toolchains"
HOST_TRIPLE = "aarch64-apple-darwin"
STABLE = rb.STABLE_TOOLCHAIN
NIGHTLY = rb.NIGHTLY_TOOLCHAIN
STEPS_CSV = rb.RESULTS_DIR / "claude-steps.csv"
SUMMARY_CSV = rb.RESULTS_DIR / "claude-summary.csv"
CAP_LOG = rb.RESULTS_DIR / "claude-cap-log.jsonl"
WS_STATE_A = 1
WS_STATE_B = 2
NOISE_STATE_BASE = 1000  # ws noise states: NOISE_STATE_BASE + cycle (never equal to A or B)
TOGGLE_TESTS = 81
WS_TESTS = 7
TEST_RESULT_RE = re.compile(r"test result: \w+\. (\d+) passed; (\d+) failed")

STEP_FIELDS = [
    "variant", "scenario", "cycle", "step", "state", "wall_s", "rc", "compiled_units", "fresh_units",
    "tests_passed", "tests_failed", "identity", "target_bytes", "store_bytes", "total_bytes", "test_bin_bytes",
]
SUMMARY_FIELDS = [
    "variant", "scenario", "cycles", "final_total", "peak_total", "final_target", "final_store", "test_bin_bytes",
    "mean_edit_s", "mean_revert_s", "mean_cycle_s", "compiled_edit", "compiled_revert", "reuse_steps",
    "reuse_hits", "tests_ok", "identity_ok", "size_ratio", "time_ratio", "score", "under_bar", "good",
]

# Cranelift as the dev backend (nightly cargo or RUSTC_BOOTSTRAP). Verified flags only.
CL_UNSTABLE = '[unstable]\ncodegen-backend = true\n'
CL_DEV = '[profile.dev]\ncodegen-backend = "cranelift"\n'


def d_env(store: Path, **extra: str) -> dict[str, str]:
    return {"CARGO_SLIM_D": "1", "CARGO_SLIM_D_STORE": str(store), **extra}


# Variant: cargo binary, toolchain for rustc, extra env (STORE placeholder -> store dir), cargo config.
VARIANTS: dict[str, dict[str, Any]] = {
    "stock": {"cargo": CARGO_STOCK, "toolchain": STABLE, "env": {}, "config": ""},
    "d": {"cargo": CARGO_PATCHED, "toolchain": STABLE, "env": {"D": "1"}, "config": ""},
    "d2": {"cargo": CARGO_CLAUDE, "toolchain": STABLE, "env": {"D": "1"}, "config": ""},
    # Known setting on top of D2: no incremental cache (D2 already serves every revisited state).
    "d2_inc0": {"cargo": CARGO_CLAUDE, "toolchain": STABLE, "env": {"D": "1", "CARGO_INCREMENTAL": "0"}, "config": ""},
    "d2_rel_inc0": {"cargo": CARGO_CLAUDE_REL, "toolchain": STABLE, "env": {"D": "1", "CARGO_INCREMENTAL": "0"},
                    "config": ""},
    "d2_keep3": {"cargo": CARGO_CLAUDE, "toolchain": STABLE, "env": {"D": "1", "CARGO_SLIM_D_UNIT_KEEP": "3"}, "config": ""},
    # Known approach on top of D2: wipe the unit out dir before a compile (upstream Cargo 1.101).
    "d2_freshout": {"cargo": CARGO_CLAUDE, "toolchain": STABLE, "env": {"D": "1", "CARGO_SLIM_D_FRESH_OUT": "1"},
                    "config": ""},
    # Official rustup cargo 1.100 (release build) and a release build of D2: realistic wall times.
    "stock_rel": {"cargo": RUSTUP_CARGO, "toolchain": STABLE, "env": {}, "config": ""},
    "d2_rel": {"cargo": CARGO_CLAUDE_REL, "toolchain": STABLE, "env": {"D": "1"}, "config": ""},
    "n_llvm": {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": {}, "config": ""},
    # B: nightly + custom driver (fixed temp object names).
    "n_b": {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": {"RUSTC_WRAPPER": "{DRIVER}"}, "config": ""},
    # D2 driving the nightly rustc (patched cargo 1.100), with and without B.
    "d2n": {"cargo": CARGO_CLAUDE, "toolchain": NIGHTLY, "env": {"D": "1"}, "config": ""},
    "d2n_b": {"cargo": CARGO_CLAUDE, "toolchain": NIGHTLY, "env": {"D": "1", "RUSTC_WRAPPER": "{DRIVER}"}, "config": ""},
    # D2 ported onto the nightly Cargo itself (ae8f06eb4, release build), with and without B.
    "d2nn": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY, "env": {"D": "1"}, "config": ""},
    "d2nn_b": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY, "env": {"D": "1", "RUSTC_WRAPPER": "{DRIVER}"},
               "config": ""},
}


def cl_config(dev: dict[str, str] | None = None, deps: dict[str, str] | None = None) -> str:
    """Cranelift dev profile plus overrides; `deps` goes to profile.dev.package."*" (all non-workspace crates)."""
    body = CL_UNSTABLE + "\n" + CL_DEV + "".join(f"{k} = {v}\n" for k, v in (dev or {}).items())
    if deps:
        body += '\n[profile.dev.package."*"]\n' + "".join(f"{k} = {v}\n" for k, v in deps.items())
    return body


# Cranelift sweep on nightly cargo: one axis at a time around the default Cranelift dev profile.
CL_SWEEP: dict[str, tuple[dict[str, str], dict[str, str] | None]] = {
    "n_cl": ({}, None),
    "n_cl_deps_llvm": ({}, {"codegen-backend": '"llvm"'}),
    "n_cl_o1": ({"opt-level": "1"}, {"opt-level": "0"}),
    "n_cl_o2": ({"opt-level": "2"}, {"opt-level": "0"}),
    "n_cl_os": ({"opt-level": '"s"'}, {"opt-level": "0"}),
    "n_cl_debug0": ({"debug": "0"}, None),
    "n_cl_debug_lt": ({"debug": '"line-tables-only"'}, None),
    "n_cl_split_off": ({"split-debuginfo": '"off"'}, None),
    "n_cl_cgu1": ({"codegen-units": "1"}, None),
    "n_cl_cgu16": ({"codegen-units": "16"}, None),
    "n_cl_inc0": ({"incremental": "false"}, None),
}
for _name, (_dev, _deps) in CL_SWEEP.items():
    VARIANTS[_name] = {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": {}, "config": cl_config(_dev, _deps)}

INC0 = {"incremental": "false"}
DEBUG0 = {"debug": "0"}
B_ENV = {"RUSTC_WRAPPER": "{DRIVER}"}
# Round 2 of the sweep: winners combined, the same settings on LLVM, and the D2/B combinations.
VARIANTS.update({
    "n_cl_inc0_debug0": {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": {}, "config": cl_config({**INC0, **DEBUG0})},
    "n_cl_inc0_cgu1": {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": {},
                       "config": cl_config({**INC0, "codegen-units": "1"})},
    "n_cl_b": {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": B_ENV, "config": cl_config()},
    "n_llvm_inc0": {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": {"CARGO_INCREMENTAL": "0"}, "config": ""},
    "n_llvm_debug0": {"cargo": RUSTUP_CARGO, "toolchain": NIGHTLY, "env": {"CARGO_PROFILE_DEV_DEBUG": "0"}, "config": ""},
    "d2nn_inc0": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY, "env": {"D": "1", "CARGO_INCREMENTAL": "0"},
                  "config": ""},
    "d2nn_cl": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY, "env": {"D": "1"}, "config": cl_config()},
    "d2nn_cl_b": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY, "env": {"D": "1", **B_ENV}, "config": cl_config()},
    "d2nn_cl_inc0": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY, "env": {"D": "1"}, "config": cl_config(INC0)},
    "d2nn_inc0_debug0": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY,
                         "env": {"D": "1", "CARGO_INCREMENTAL": "0", "CARGO_PROFILE_DEV_DEBUG": "0"}, "config": ""},
    "d2nn_debug0": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY,
                    "env": {"D": "1", "CARGO_PROFILE_DEV_DEBUG": "0"}, "config": ""},
    "d2nn_cl_inc0_debug0": {"cargo": CARGO_NIGHTLY_D2, "toolchain": NIGHTLY, "env": {"D": "1"},
                            "config": cl_config({**INC0, **DEBUG0})},
})


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def total_bytes(paths: list[Path]) -> int:
    """Allocated bytes under `paths`, each inode counted once (like `du -s a b` with hard links)."""
    seen: set[tuple[int, int]] = set()
    total = 0
    for root in paths:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames + filenames:
                try:
                    st = os.lstat(os.path.join(dirpath, name))
                except FileNotFoundError:
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                total += st.st_blocks * BYTES_PER_BLOCK
        st = os.lstat(root)
        total += st.st_blocks * BYTES_PER_BLOCK
    return total


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cap_check(stage: str) -> None:
    usage = rb.experiment_usage()
    row = {"time": rb.tz_now(), "stage": stage, **usage}
    rb.append_jsonl(CAP_LOG, row)
    if usage["total"] > rb.CAP_BYTES:
        raise SystemExit(f"50 GB cap exceeded: {usage}")
    if usage["free"] < rb.MIN_FREE_BYTES:
        raise SystemExit(f"free disk below 20 GiB: {usage}")


def make_env(spec: dict[str, Any], target: Path, store: Path) -> dict[str, str]:
    env = rb.base_env(spec["toolchain"])
    env.pop("CI", None)
    env.update(CARGO_TARGET_DIR=str(target), TMPDIR=str(TMP_DIR), CARGO_TERM_COLOR="never")
    # A cargo called by path with RUSTUP_TOOLCHAIN=<short name> cannot fingerprint the rustup proxy's
    # rustc (it looks for toolchains/<short name>/bin/rustc), disables its rustc info cache and re-runs
    # `rustc -vV` plus the target queries on every call (75-150 ms per step, more with a wrapper).
    # The rustup proxy itself exports the full name, so proxy-invoked cargos never had this. Give every
    # variant, the baseline included, the full toolchain name and the toolchain's own binaries.
    full = f"{spec['toolchain']}-{HOST_TRIPLE}"
    tc_bin = TOOLCHAINS / full / "bin"
    env.update(RUSTUP_TOOLCHAIN=full, RUSTC=str(tc_bin / "rustc"), RUSTDOC=str(tc_bin / "rustdoc"))
    for k, v in spec["env"].items():
        if k == "D":
            env.update(d_env(store))
        else:
            env[k] = v.replace("{STORE}", str(store)).replace("{DRIVER}", str(DRIVER))
    return env


def run_cargo_test(cargo: Path, fixture: Path, env: dict[str, str], ws: bool) -> dict[str, Any]:
    args = [str(cargo), "test", "--message-format=json-render-diagnostics"]
    if ws:
        args.append("--workspace")
    t0 = time.perf_counter()
    proc = subprocess.run(args, cwd=fixture, env=env, capture_output=True, text=True, check=False)
    wall = time.perf_counter() - t0
    compiled = fresh = passed = failed = 0
    executables: dict[str, Path] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("{"):
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("reason") == "compiler-artifact":
                if msg.get("fresh"):
                    fresh += 1
                else:
                    compiled += 1
                exe = msg.get("executable")
                if exe and msg.get("profile", {}).get("test"):
                    executables[msg["target"]["name"] + ":" + ",".join(msg["target"]["kind"])] = Path(exe)
            continue
        m = TEST_RESULT_RE.search(line)
        if m:
            passed += int(m.group(1))
            failed += int(m.group(2))
    return {"wall": wall, "rc": proc.returncode, "compiled": compiled, "fresh": fresh, "passed": passed,
            "failed": failed, "executables": executables, "stderr": proc.stderr, "stdout": proc.stdout}


def set_marker(fixture: Path, label: str) -> None:
    """Toggle fixture state: `let marker = "TOGGLE_<label>";` (A = original, B = edit, N<k> = noise)."""
    lib = fixture / "src" / "lib.rs"
    text = lib.read_text(encoding="utf-8")
    new, n = re.subn(r'let marker = "TOGGLE_[A-Z0-9]+";', f'let marker = "TOGGLE_{label}";', text, count=1)
    if n != 1:
        raise RuntimeError("toggle marker missing; fixture not in expected state")
    lib.write_text(new, encoding="utf-8")


def steps_for(scenario: str, cycles: int) -> list[tuple[int, str, str]]:
    """(cycle, step kind, state label). Cycle 0 is the cold build of state A."""
    out = [(0, "init", "A")]
    for c in range(1, cycles + 1):
        out += [(c, "edit", "B"), (c, "revert", "A")]
        if scenario.endswith("_noise"):
            out += [(c, "noise", f"N{c}"), (c, "revert_noise", "A")]
    return out


def apply_state(scenario: str, fixture: Path, state: str) -> None:
    if scenario.startswith("toggle"):
        set_marker(fixture, state)
    else:
        n = {"A": WS_STATE_A, "B": WS_STATE_B}.get(state)
        rb.apply_edit(fixture, n if n is not None else NOISE_STATE_BASE + int(state[1:]))


def append_csv(path: Path, fields: list[str], row: dict[str, Any]) -> None:
    new = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in fields})


def run(variant: str, scenario: str, cycles: int) -> dict[str, Any]:
    spec = VARIANTS[variant]
    cargo = Path(spec["cargo"])
    if not cargo.is_file():
        raise SystemExit(f"missing cargo binary {cargo}")
    name = f"{variant}--{scenario}"
    fixture, target, store = FIXTURES / name, TARGETS / name, STORES / name
    for d in (fixture, target, store):
        if d.exists():
            shutil.rmtree(d)
    for d in (TMP_DIR, LOGS, FIXTURES):
        d.mkdir(parents=True, exist_ok=True)
    cap_check(f"before {name}")
    ws = scenario.startswith("ws")
    if ws:
        rb.write_fixture(fixture)
    else:
        rt.write_manytests(fixture)
    rt.write_config(fixture, spec["config"])
    env = make_env(spec, target, store)
    lock = FIXTURES / ("ws.Cargo.lock" if ws else "toggle.Cargo.lock")
    if lock.exists():
        shutil.copy(lock, fixture / "Cargo.lock")
    expected_tests = WS_TESTS if ws else TOGGLE_TESTS
    reference: dict[str, dict[str, str]] = {}  # state -> executable key -> sha of first build
    rows: list[dict[str, Any]] = []
    log_path = LOGS / f"{name}.log"
    with log_path.open("w", encoding="utf-8") as lf:
        for cycle, kind, state in steps_for(scenario, cycles):
            apply_state(scenario, fixture, state)
            r = run_cargo_test(cargo, fixture, env, ws)
            lf.write(f"=== cycle {cycle} {kind} {state} rc={r['rc']} compiled={r['compiled']}\n{r['stderr']}\n")
            if cycle == 0 and not lock.exists() and (fixture / "Cargo.lock").exists():
                shutil.copy(fixture / "Cargo.lock", lock)
            shas = {k: sha256(p) for k, p in r["executables"].items() if p.is_file()}
            ref = reference.setdefault(state, shas)
            identity = "same" if shas == ref and shas else ("missing" if not shas else "differs")
            target_b = total_bytes([target])
            store_b = total_bytes([store])
            row = {
                "variant": variant, "scenario": scenario, "cycle": cycle, "step": kind, "state": state,
                "wall_s": f"{r['wall']:.3f}", "rc": r["rc"], "compiled_units": r["compiled"],
                "fresh_units": r["fresh"], "tests_passed": r["passed"], "tests_failed": r["failed"],
                "identity": identity, "target_bytes": target_b, "store_bytes": store_b,
                "total_bytes": total_bytes([target, store]),
                "test_bin_bytes": max((p.stat().st_size for p in r["executables"].values() if p.is_file()), default=0),
            }
            rows.append(row)
            append_csv(STEPS_CSV, STEP_FIELDS, row)
            ok = r["rc"] == 0 and r["failed"] == 0 and r["passed"] == expected_tests
            print(f"  c{cycle:02d} {kind:12s} {state:4s} {r['wall']:.3f}s compiled={r['compiled']} "
                  f"tests={r['passed']}/{r['failed']} id={identity} total={row['total_bytes']:,}"
                  + ("" if ok else "  <-- FAIL"), flush=True)
    summary = summarize(rows, expected_tests)
    append_csv(SUMMARY_CSV, SUMMARY_FIELDS, summary)
    log(f"{name}: peak {summary['peak_total']:,} final {summary['final_total']:,} cycle {summary['mean_cycle_s']} s "
        f"tests_ok={summary['tests_ok']} identity_ok={summary['identity_ok']}")
    cap_check(f"after {name}")
    shutil.rmtree(target, ignore_errors=True)
    shutil.rmtree(store, ignore_errors=True)
    return summary


def summarize(rows: list[dict[str, Any]], expected_tests: int) -> dict[str, Any]:
    first = rows[0]
    loop = [r for r in rows if int(r["cycle"]) > 0]
    cycles = max(int(r["cycle"]) for r in rows)
    by = lambda kinds: [r for r in loop if r["step"] in kinds]  # noqa: E731
    mean = lambda rs: sum(float(r["wall_s"]) for r in rs) / len(rs) if rs else 0.0  # noqa: E731
    per_cycle = [sum(float(r["wall_s"]) for r in loop if int(r["cycle"]) == c) for c in range(1, cycles + 1)]
    # Reuse steps: every revert, and every edit from cycle 2 on (state B was built in cycle 1).
    reuse = [r for r in loop if r["step"].startswith("revert") or (r["step"] == "edit" and int(r["cycle"]) > 1)]
    tests_ok = all(int(r["rc"]) == 0 and int(r["tests_failed"]) == 0 and int(r["tests_passed"]) == expected_tests
                   for r in rows)
    identity_ok = all(r["identity"] == "same" for r in rows)
    return {
        "variant": first["variant"], "scenario": first["scenario"], "cycles": cycles,
        "final_total": rows[-1]["total_bytes"], "peak_total": max(int(r["total_bytes"]) for r in rows),
        "final_target": rows[-1]["target_bytes"], "final_store": rows[-1]["store_bytes"],
        "test_bin_bytes": rows[-1]["test_bin_bytes"],
        "mean_edit_s": f"{mean(by({'edit'})):.3f}", "mean_revert_s": f"{mean(by({'revert'})):.3f}",
        "mean_cycle_s": f"{sum(per_cycle) / len(per_cycle):.3f}",
        "compiled_edit": sum(int(r["compiled_units"]) for r in by({"edit"})),
        "compiled_revert": sum(int(r["compiled_units"]) for r in by({"revert"})),
        "reuse_steps": len(reuse), "reuse_hits": sum(1 for r in reuse if int(r["compiled_units"]) == 0),
        "tests_ok": tests_ok, "identity_ok": identity_ok,
    }


def score() -> None:
    """Recompute ratios and scores for the latest summary row of every (variant, scenario)."""
    with SUMMARY_CSV.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        latest[(r["variant"], r["scenario"])] = r
    out = []
    for (variant, scenario), r in latest.items():
        base = latest.get((BASELINE_VARIANT, scenario))
        if base is not None and base["cycles"] == r["cycles"]:
            size_ratio = int(r["peak_total"]) / int(base["peak_total"])
            time_ratio = float(r["mean_cycle_s"]) / float(base["mean_cycle_s"])
            valid = r["tests_ok"] == "True" and r["identity_ok"] == "True"
            r["size_ratio"] = f"{size_ratio:.3f}"
            r["time_ratio"] = f"{time_ratio:.3f}"
            r["score"] = f"{size_ratio * time_ratio:.4f}" if valid else "invalid"
            r["good"] = valid and int(r["peak_total"]) <= SOFT_BAR_BYTES and time_ratio < 1
        r["under_bar"] = int(r["peak_total"]) <= SOFT_BAR_BYTES
        out.append(r)
    out.sort(key=lambda r: (r["scenario"], float(r["score"]) if r.get("score") not in ("", "invalid", None) else 9e9))
    with SUMMARY_CSV.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=SUMMARY_FIELDS)
        w.writeheader()
        for r in out:
            w.writerow({k: r.get(k, "") for k in SUMMARY_FIELDS})
    for r in out:
        print(f"{r['scenario']:13s} {r['variant']:28s} peak={int(r['peak_total']):>12,} cycle={r['mean_cycle_s']}s "
              f"score={r.get('score', '')} tests={r['tests_ok']} id={r['identity_ok']}")


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "list":
        print("\n".join(VARIANTS))
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "score":
        score()
        return 0
    if len(sys.argv) >= 4 and sys.argv[1] == "run":
        cycles = int(sys.argv[4]) if len(sys.argv) > 4 else CYCLES
        for variant in sys.argv[2].split(","):
            for scenario in sys.argv[3].split(","):
                log(f"run {variant} {scenario} ({cycles} cycles)")
                run(variant, scenario, cycles)
        score()
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
