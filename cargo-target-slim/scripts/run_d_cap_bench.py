#!/usr/bin/env python3
"""D with a bounded generation store: target/ + store counted together, 20 cycles.

Scenarios (fixture kind x noise):
  toggle     single-crate fixture, per cycle: edit(B) -> revert(A)
  toggle_noise  per cycle: edit(B) -> revert(A) -> unique edit N_k -> revert(A)   (new generations every cycle, so a cap can bite)
  ws         3-crate workspace, core toggled state2 <-> state1
  ws_noise   same plus a unique state per cycle
A "reuse expected" step is a step whose content was built before (revert to A, edit to B from cycle 2 on, any ws state seen before);
hit rate = steps with zero rustc invocations / such steps.

Usage: run_d_cap_bench.py <name> <kind: toggle|ws> <noise: 0|1> <budget_bytes|default> <unit_keep>
  name is used for fixture/target/store directories and the result rows.
"""

from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import run_bench as rb
import run_d_bench as db
import run_toggle_bench as rt

CYCLES = 20
SOFT_BAR_BYTES = 100_000_000
OUT_CSV = rb.RESULTS_DIR / "d-cap-results.csv"
LOG_DIR = rb.EXP_ROOT / "d-cap-logs"
FIELDS = [
    "run", "cycle", "step", "reuse_expected", "wall_s", "rc", "rustc_invocations", "target_bytes", "store_bytes",
    "total_bytes", "growth_bytes", "stores", "restores", "evictions_budget", "evictions_unit_keep", "over_budget",
    "tests_passed", "tests_failed", "names_match", "binary_sha_match_original",
]


def du(path: Path) -> int:
    return rb.du_bytes(path) if path.exists() else 0


def events(store: Path) -> dict[str, int]:
    out = {"store": 0, "restore": 0, "evict-budget": 0, "evict-unit-keep": 0, "over-budget-current-only": 0}
    f = store / "EVENTS.log"
    if f.exists():
        for ln in f.read_text().splitlines():
            k = ln.split(" ", 1)[0]
            if k in out:
                out[k] += 1
    return out


def noise_edit(fixture: Path, k: int | None) -> None:
    lib = fixture / "src" / "lib.rs"
    text = lib.read_text(encoding="utf-8")
    text = re.sub(r'let marker = "TOGGLE_[A-Z0-9]+";', f'let marker = "{"TOGGLE_A" if k is None else f"TOGGLE_N{k}"}";', text, count=1)
    lib.write_text(text, encoding="utf-8")


def run(name: str, kind: str, noise: bool, budget: str, unit_keep: str) -> None:
    cargo = db.BIN_DIR / "cargo-patched"
    fixture = rb.EXP_ROOT / "fixtures" / name
    target = rb.EXP_ROOT / "targets" / name
    store = rb.EXP_ROOT / "d-store" / name
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for stale in (target, store):
        if stale.exists():
            shutil.rmtree(stale)
    count_log = LOG_DIR / f"{name}.tsv"
    count_log.unlink(missing_ok=True)
    ws = kind == "ws"
    if ws:
        rb.write_fixture(fixture)
    else:
        rt.write_manytests(fixture)
        rt.set_toggle(fixture, edited=False)
    rt.write_config(fixture, "")
    env = rb.base_env(rb.STABLE_TOOLCHAIN)
    env.update(CARGO_TARGET_DIR=str(target), RUSTC_WRAPPER=str(rb.SLIM_BIN), RUSTC_SLIM_CLEAN="0", RUSTC_SLIM_LOG=str(count_log),
               CARGO_LOG="cargo::compiler::fingerprint=info", CARGO_SLIM_D="1", CARGO_SLIM_D_STORE=str(store),
               CARGO_SLIM_D_UNIT_KEEP=unit_keep)
    if budget != "default":
        env["CARGO_SLIM_D_STORE_MAX_BYTES"] = budget
    subprocess.run([str(cargo), "generate-lockfile"], cwd=fixture, env=env, capture_output=True, check=False)
    seen: set[str] = set()
    ref_names: dict[str, str] = {}
    sha_ref: dict[str, str] = {}
    prev = 0

    def apply(state: str) -> None:
        if ws:
            rb.apply_edit(fixture, {"A": 1, "B": 2}[state] if state in ("A", "B") else int(state[1:]) + 100)
        elif state == "A":
            noise_edit(fixture, None)
        elif state == "B":
            noise_edit(fixture, None)
            rt.set_toggle(fixture, edited=True)
        else:
            noise_edit(fixture, int(state[1:]))

    def step(cycle: int, label: str, state: str) -> None:
        nonlocal prev
        if not (ws and label == "initial"):
            pass
        apply(state)
        n0 = count_log.read_text().count("\tcompile\t") if count_log.exists() else 0
        t0 = time.perf_counter()
        args = ["test", "--workspace", "--offline"] if ws else ["test", "--offline"]
        proc = subprocess.run([str(cargo), *args], cwd=fixture, env=env, text=True, capture_output=True, check=False)
        wall = time.perf_counter() - t0
        out = proc.stdout + proc.stderr
        n1 = count_log.read_text().count("\tcompile\t") if count_log.exists() else 0
        t_size, s_size = du(target), du(store)
        ev = events(store)
        nh = db.names_hash(out)
        sha = "" if ws else db.sha8(db.test_binary(target))
        expected = state in seen
        seen.add(state)
        key = state if state in ("A", "B") else "N"
        match = ""
        if state in ("A", "B"):
            if state not in ref_names:
                ref_names[state], sha_ref[state] = nh, sha
            match = str(nh == ref_names[state]).lower()
            shamatch = "orig" if cycle == 0 and state == "A" else str(sha == sha_ref[state]).lower() if not ws else "n/a"
        else:
            shamatch = "n/a"
        row = {
            "run": name, "cycle": cycle, "step": label, "reuse_expected": str(expected and state in ("A", "B")).lower(), "wall_s": f"{wall:.3f}",
            "rc": proc.returncode, "rustc_invocations": n1 - n0, "target_bytes": t_size, "store_bytes": s_size,
            "total_bytes": t_size + s_size, "growth_bytes": t_size + s_size - prev, "stores": ev["store"], "restores": ev["restore"],
            "evictions_budget": ev["evict-budget"], "evictions_unit_keep": ev["evict-unit-keep"], "over_budget": ev["over-budget-current-only"],
            "tests_passed": sum(int(m) for m in re.findall(r"(\d+) passed", out)),
            "tests_failed": sum(int(m) for m in re.findall(r"(\d+) failed", out)),
            "names_match": match, "binary_sha_match_original": shamatch,
        }
        prev = t_size + s_size
        for dest in (OUT_CSV, rb.EXP_ROOT / "d-cap-results.csv"):
            new = not dest.exists()
            with dest.open("a", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=FIELDS)
                if new:
                    w.writeheader()
                w.writerow(row)
        (LOG_DIR / f"{name}-c{cycle:02d}-{label}.log").write_text(out, encoding="utf-8")
        rb.log(f"{name} c{cycle} {label} total={t_size + s_size} (target {t_size} store {s_size}) rustc={n1 - n0} ev={ev['evict-budget']}/{ev['evict-unit-keep']} passed={row['tests_passed']} wall={wall:.2f}")

    rt.cap_check(name, 0, 128 << 20, [target, fixture], f"before {name}")
    step(0, "initial_A", "A")
    for cycle in range(1, CYCLES + 1):
        rt.cap_check(name, cycle, 32 << 20, [target, fixture], f"before {name} cycle {cycle}")
        step(cycle, "after_edit_B", "B")
        step(cycle, "after_revert_A", "A")
        if noise:
            step(cycle, f"after_noise_N{cycle}", f"N{cycle}")
            step(cycle, "after_noise_revert_A", "A")
    usage = rb.experiment_usage()
    rb.update_peak(usage["total"])


def main() -> int:
    meta = json.loads((rb.RESULTS_DIR / "meta.json").read_text(encoding="utf-8"))
    rb.registry_baseline = int(meta["registry_baseline_bytes"])
    if len(sys.argv) != 6:
        print(__doc__)
        return 2
    _, name, kind, noise, budget, keep = sys.argv
    run(name, kind, noise == "1", budget, keep)
    (rb.RESULTS_DIR / "peak-d-cap.json").write_text(
        json.dumps({"peak_experiment_bytes": rb.peak_experiment_bytes, "enforcement_events": rb.enforcement_events, "finished": rb.tz_now()}, indent=2) + "\n",
        encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
