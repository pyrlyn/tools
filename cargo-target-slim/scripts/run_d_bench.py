#!/usr/bin/env python3
"""Approach D: does a revert re-emit files? Toggle scenario with a locally built cargo.

Per step it records cargo's fingerprint decisions (CARGO_LOG), the number of real rustc
invocations (a counting pass-through wrapper), a before/after snapshot diff of target/
(new paths, new inodes, changed mtimes), size, growth, test results and a correctness check
against the first build of the original source.

Usage: run_d_bench.py <variant> [<variant> ...]    variants: stock checksum patched
The cargo binaries are explicit paths under ~/Grok/cargo-target-slim-exp/cargo-d-bin; the system
cargo is never replaced.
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
BIN_DIR = rb.EXP_ROOT / "cargo-d-bin"
OUT_CSV = rb.RESULTS_DIR / "d-results.csv"
DIFF_JSONL = rb.RESULTS_DIR / "d-diffs.jsonl"
LOG_DIR = rb.EXP_ROOT / "d-logs"
FIELDS = [
    "variant", "cycle", "step", "wall_s", "rc", "rustc_invocations", "compiling_lines", "dirty_units",
    "new_files", "new_inodes", "changed_mtime", "deleted_files", "target_bytes", "growth_bytes",
    "unit_files", "object_files", "tests_passed", "tests_failed", "names_match_original",
    "binary_sha_match_original", "test_binary_sha8", "binary_marker", "notes",
]

VARIANTS = {
    "stock": {"cargo": "cargo-stock", "env": {}, "config": ""},
    "checksum": {
        "cargo": "cargo-stock",
        "env": {"RUSTC_BOOTSTRAP": "1"},
        "config": "[unstable]\nchecksum-freshness = true\n\n[build]\nfingerprint = \"content\"\n",
    },
    "patched": {"cargo": "cargo-patched", "env": {"CARGO_SLIM_D": "1"}, "config": ""},
    "patched_checksum": {
        "cargo": "cargo-patched",
        "env": {"CARGO_SLIM_D": "1", "RUSTC_BOOTSTRAP": "1"},
        "config": "[unstable]\nchecksum-freshness = true\n\n[build]\nfingerprint = \"content\"\n",
    },
}


def log(msg: str) -> None:
    rb.log(msg)


def snapshot(root: Path) -> dict[str, tuple[int, int, int]]:
    snap: dict[str, tuple[int, int, int]] = {}
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            snap[p[len(str(root)) + 1:]] = (st.st_ino, st.st_mtime_ns, st.st_size)
    return snap


def diff(before: dict[str, tuple[int, int, int]], after: dict[str, tuple[int, int, int]]) -> dict[str, Any]:
    created = [p for p in after if p not in before]
    deleted = [p for p in before if p not in after]
    changed = [p for p in after if p in before and after[p][1] != before[p][1]]
    new_inodes = [p for p in after if p in before and after[p][0] != before[p][0]]
    return {
        "created": created, "deleted": deleted, "changed_mtime": changed, "new_inodes": new_inodes,
        "created_detail": [(p, after[p][0], after[p][1], after[p][2]) for p in created[:15]],
        "changed_detail": [(p, before[p][1], after[p][1]) for p in changed[:15]],
    }


def test_binary(target: Path) -> Path | None:
    best: tuple[int, Path] | None = None
    for p in (target / "debug" / "build" / "manytests").glob("*/out/manytests-*"):
        if p.is_file() and "." not in p.name and os.access(p, os.X_OK):
            sz = p.stat().st_size
            if best is None or sz > best[0]:
                best = (sz, p)
    return best[1] if best else None


def sha8(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def marker_of(path: Path | None) -> str:
    """Which toggle marker string is compiled into the test binary (proves the binary matches the source)."""
    if path is None or not path.is_file():
        return ""
    data = path.read_bytes()
    found = [m for m in ("TOGGLE_A", "TOGGLE_B") if m.encode() in data]
    return "+".join(found) or "none"


def names_hash(out: str) -> str:
    names = sorted(re.findall(r"^test (\S+) \.\.\. (\w+)", out, flags=re.M))
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()[:12]


def append(row: dict[str, Any]) -> None:
    for dest in (OUT_CSV, rb.EXP_ROOT / "d-results.csv"):
        new = not dest.exists()
        with dest.open("a", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in FIELDS})


def run_variant(name: str) -> None:
    spec = VARIANTS[name]
    cargo = BIN_DIR / spec["cargo"]
    if not cargo.is_file():
        raise SystemExit(f"missing {cargo}")
    variant = f"d_{name}"
    fixture = rb.EXP_ROOT / "fixtures" / variant
    target = rb.EXP_ROOT / "targets" / variant
    store = rb.EXP_ROOT / "d-store" / variant
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # Every variant starts from nothing (this job's own dirs only).
    for stale in (target, store):
        if stale.exists():
            shutil.rmtree(stale)
    slim_log = LOG_DIR / f"{variant}.tsv"
    slim_log.unlink(missing_ok=True)
    rt.write_manytests(fixture)
    rt.write_config(fixture, spec["config"])
    rt.set_toggle(fixture, edited=False)
    env = rb.base_env(rb.STABLE_TOOLCHAIN)
    env.update(
        CARGO_TARGET_DIR=str(target),
        RUSTC_WRAPPER=str(rb.SLIM_BIN),
        RUSTC_SLIM_CLEAN="0",  # pure counting pass-through
        RUSTC_SLIM_LOG=str(slim_log),
        CARGO_LOG="cargo::compiler::fingerprint=info",
        CARGO_SLIM_D_STORE=str(store),
    )
    env.update(spec["env"])
    subprocess.run([str(cargo), "generate-lockfile"], cwd=fixture, env=env, capture_output=True, check=False)

    def one_step(cycle: int, step: str, prev_size: int) -> tuple[int, str, str, str]:
        before = snapshot(target) if target.exists() else {}
        n_before = slim_log.read_text().count("\tcompile\t") if slim_log.exists() else 0
        t0 = time.perf_counter()
        proc = subprocess.run([str(cargo), "test", "--offline"], cwd=fixture, env=env, text=True, capture_output=True, check=False)
        wall = time.perf_counter() - t0
        after = snapshot(target)
        d = diff(before, after)
        n_after = slim_log.read_text().count("\tcompile\t") if slim_log.exists() else 0
        out = proc.stdout + proc.stderr
        size = rb.du_bytes(target)
        bin_path = test_binary(target)
        passed, failed = (sum(int(m) for m in re.findall(rf"(\d+) {w}", out)) for w in ("passed", "failed"))
        measured = rb.measure_dirs(target, None)
        objs = sum(1 for p in after if p.endswith(".rcgu.o"))
        row = {
            "variant": variant, "cycle": cycle, "step": step, "wall_s": f"{wall:.3f}", "rc": proc.returncode,
            "rustc_invocations": n_after - n_before,
            "compiling_lines": len(re.findall(r"^\s*Compiling ", out, flags=re.M)),
            "dirty_units": len(re.findall(r"fingerprint dirty for", out)),
            "new_files": len(d["created"]), "new_inodes": len(d["new_inodes"]), "changed_mtime": len(d["changed_mtime"]),
            "deleted_files": len(d["deleted"]), "target_bytes": size, "growth_bytes": size - prev_size,
            "unit_files": measured["unit_files"], "object_files": objs, "tests_passed": passed, "tests_failed": failed,
            "test_binary_sha8": sha8(bin_path), "binary_marker": marker_of(bin_path),
        }
        return_state = (names_hash(out), sha8(bin_path))
        row["_names"], row["_sha"] = return_state
        fp_lines = [ln.split("fingerprint: ", 1)[-1][:200] for ln in out.splitlines() if "dirty:" in ln or "stale:" in ln or "fingerprint dirty" in ln or "fresh" in ln.lower() and "fingerprint" in ln]
        with DIFF_JSONL.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"variant": variant, "cycle": cycle, "step": step, "created": d["created_detail"],
                                 "changed_mtime": d["changed_detail"], "deleted": d["deleted"][:15],
                                 "counts": {k: len(d[k]) for k in ("created", "deleted", "changed_mtime", "new_inodes")},
                                 "fingerprint_log": fp_lines[:12]}) + "\n")
        (LOG_DIR / f"{variant}-c{cycle:02d}-{step}.log").write_text(out, encoding="utf-8")
        globals().setdefault("_rows", []).append(row)
        return size, row["_names"], row["_sha"], json.dumps(row)

    rt.cap_check(variant, 0, 64 << 20, [target, fixture], f"before {variant}")
    size, names0, sha0, _ = one_step(0, "initial_A", 0)
    row0 = globals()["_rows"].pop()
    for k in ("_names", "_sha"):
        row0.pop(k, None)
    row0.update(names_match_original="orig", binary_sha_match_original="orig")
    append(row0)
    log(f"{variant} initial size={size} tests={row0['tests_passed']} sha={sha0}")
    peak = size
    for cycle in range(1, CYCLES + 1):
        rt.cap_check(variant, cycle, 32 << 20, [target, fixture], f"before {variant} cycle {cycle}")
        for step, edited in (("after_edit", True), ("after_revert", False), ("idle_after_revert", False)):
            if step != "idle_after_revert":  # idle: do not touch the source at all
                rt.set_toggle(fixture, edited=edited)
            size_new, names, sha, _ = one_step(cycle, step, size)
            row = globals()["_rows"].pop()
            row.pop("_names", None)
            row.pop("_sha", None)
            row["names_match_original"] = "n/a" if edited else str(names == names0).lower()
            row["binary_sha_match_original"] = "n/a" if edited else str(sha == sha0).lower()
            if step == "idle_after_revert":
                row["notes"] = "no source change; every unit should be Fresh"
            append(row)
            size = size_new
            peak = max(peak, size)
            log(f"{variant} c{cycle} {step} size={size} rustc={row['rustc_invocations']} dirty={row['dirty_units']} new_files={row['new_files']} new_inodes={row['new_inodes']} passed={row['tests_passed']} wall={row['wall_s']}")
    usage = rb.experiment_usage()
    rb.update_peak(usage["total"])
    log(f"{variant} done peak_target={peak} final_total={usage['total']}")


WS_CSV = rb.RESULTS_DIR / "d-workspace-results.csv"
WS_FIELDS = ["variant", "cycle", "step", "wall_s", "rc", "rustc_invocations", "dirty_units", "new_files", "target_bytes",
             "tests_passed", "tests_failed", "names_match_same_state"]


def workspace_scenario(name: str) -> None:
    """3-crate workspace (core -> util -> app + integration test): toggle core between two states.

    A change in `core` dirties its dependents, so this checks that restoring generations stays
    consistent across dependency edges. State 1 and 2 are written with run_bench.apply_edit.
    """
    spec = VARIANTS[name]
    cargo = BIN_DIR / spec["cargo"]
    variant = f"dw_{name}"
    fixture = rb.EXP_ROOT / "fixtures" / variant
    target = rb.EXP_ROOT / "targets" / variant
    store = rb.EXP_ROOT / "d-store" / variant
    for stale in (target, store):
        if stale.exists():
            shutil.rmtree(stale)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    slim_log = LOG_DIR / f"{variant}.tsv"
    slim_log.unlink(missing_ok=True)
    rb.write_fixture(fixture)
    rt.write_config(fixture, spec["config"])
    env = rb.base_env(rb.STABLE_TOOLCHAIN)
    env.update(CARGO_TARGET_DIR=str(target), RUSTC_WRAPPER=str(rb.SLIM_BIN), RUSTC_SLIM_CLEAN="0",
               RUSTC_SLIM_LOG=str(slim_log), CARGO_LOG="cargo::compiler::fingerprint=info", CARGO_SLIM_D_STORE=str(store))
    env.update(spec["env"])
    subprocess.run([str(cargo), "generate-lockfile"], cwd=fixture, env=env, capture_output=True, check=False)
    reference: dict[int, str] = {}
    prev = 0
    for cycle in range(0, 11):
        for step, state in ((f"state{1}", 1), (f"state{2}", 2)) if cycle else (("state1", 1),):
            rb.apply_edit(fixture, state)
            before = snapshot(target) if target.exists() else {}
            n0 = slim_log.read_text().count("\tcompile\t") if slim_log.exists() else 0
            t0 = time.perf_counter()
            proc = subprocess.run([str(cargo), "test", "--workspace", "--offline"], cwd=fixture, env=env, text=True, capture_output=True, check=False)
            wall = time.perf_counter() - t0
            after = snapshot(target)
            out = proc.stdout + proc.stderr
            n1 = slim_log.read_text().count("\tcompile\t") if slim_log.exists() else 0
            nh = names_hash(out)
            reference.setdefault(state, nh)
            size = rb.du_bytes(target)
            row = {
                "variant": variant, "cycle": cycle, "step": step, "wall_s": f"{wall:.3f}", "rc": proc.returncode,
                "rustc_invocations": n1 - n0, "dirty_units": len(re.findall(r"fingerprint dirty for", out)),
                "new_files": len([p for p in after if p not in before]), "target_bytes": size,
                "tests_passed": sum(int(m) for m in re.findall(r"(\d+) passed", out)),
                "tests_failed": sum(int(m) for m in re.findall(r"(\d+) failed", out)),
                "names_match_same_state": str(nh == reference[state]).lower(),
            }
            for dest in (WS_CSV, rb.EXP_ROOT / "d-workspace-results.csv"):
                new = not dest.exists()
                with dest.open("a", encoding="utf-8", newline="") as fh:
                    w = csv.DictWriter(fh, fieldnames=WS_FIELDS)
                    if new:
                        w.writeheader()
                    w.writerow(row)
            log(f"{variant} c{cycle} {step} rustc={row['rustc_invocations']} dirty={row['dirty_units']} new_files={row['new_files']} size={size} passed={row['tests_passed']} failed={row['tests_failed']} same_state_names={row['names_match_same_state']}")
            prev = size
    rt.cap_check(variant, None, 0, [], f"after {variant}")


def main() -> int:
    meta = json.loads((rb.RESULTS_DIR / "meta.json").read_text(encoding="utf-8"))
    rb.registry_baseline = int(meta["registry_baseline_bytes"])
    if sys.argv[1:2] == ["workspace"]:
        for n in sys.argv[2:]:
            workspace_scenario(n)
        return 0
    names = sys.argv[1:]
    if not names or any(n not in VARIANTS for n in names):
        print(__doc__)
        return 2
    for n in names:
        run_variant(n)
    (rb.RESULTS_DIR / "peak-d.json").write_text(
        json.dumps({"peak_experiment_bytes": rb.peak_experiment_bytes, "enforcement_events": rb.enforcement_events, "finished": rb.tz_now()}, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
