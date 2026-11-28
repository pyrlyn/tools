#!/usr/bin/env python3
"""Approaches B (custom rustc driver) and C (persistent test host) and their combinations with D.

Same toggle scenario and metrics as run_d_bench.py: 20 cycles of edit -> build/test -> revert -> build/test -> idle,
per step the Compiling/dirty lines (CARGO_LOG), real rustc invocations, a before/after snapshot diff of the target
dir (new paths, new inodes, changed mtimes), size/growth/peak, tests, and binary equality against the first build.

Variants (name -> cargo, rustc, wrapper, runner):
  n_stock  stock cargo 1.100, nightly rustc, counting wrapper, `cargo test`       (control for B: same compiler as the driver)
  b        stock cargo, nightly rustc through rustc-slim-driver, `cargo test`
  c        stock cargo, stable rustc 1.100, counting wrapper, build test dylib + persistent test-host
  bc       stock cargo, nightly + driver, test-host
  dc       patched cargo (D), stable rustc, test-host
  db       patched cargo (D), nightly + driver, `cargo test`
  dbc      patched cargo (D), nightly + driver, test-host
"""

from __future__ import annotations

import csv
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
import run_d_bench as db
import run_toggle_bench as rt

CYCLES = 20
OUT_CSV = rb.RESULTS_DIR / "bsc-results.csv"
DIFF_JSONL = rb.RESULTS_DIR / "bsc-diffs.jsonl"
LOG_DIR = rb.EXP_ROOT / "bsc-logs"
DRIVER = rb.EXP_ROOT / "driver-target" / "release" / "rustc-slim-driver"
HOST = rb.EXP_ROOT / "host-target" / "release" / "test-host"
NIGHTLY_RUSTC = rb.HOME / ".rustup" / "toolchains" / f"{rb.NIGHTLY_TOOLCHAIN}-aarch64-apple-darwin" / "bin" / "rustc"
FIELDS = [
    "variant", "cycle", "step", "wall_s", "rc", "rustc_invocations", "compiling_lines", "dirty_units",
    "new_files", "new_inodes", "changed_mtime", "deleted_files", "target_bytes", "growth_bytes",
    "unit_files", "object_files", "rcgu_objects", "tests_passed", "tests_failed", "names_match_original",
    "binary_sha_match_original", "test_binary_sha8", "binary_marker", "host_load_ms", "host_run_ms", "notes",
]

SPEC: dict[str, dict[str, Any]] = {
    "n_stock": {"cargo": "cargo-stock", "nightly": True, "driver": False, "host": False},
    "b": {"cargo": "cargo-stock", "nightly": True, "driver": True, "host": False},
    "c": {"cargo": "cargo-stock", "nightly": False, "driver": False, "host": True},
    "bc": {"cargo": "cargo-stock", "nightly": True, "driver": True, "host": True},
    "dc": {"cargo": "cargo-patched", "nightly": False, "driver": False, "host": True},
    "db": {"cargo": "cargo-patched", "nightly": True, "driver": True, "host": False},
    "dbc": {"cargo": "cargo-patched", "nightly": True, "driver": True, "host": True},
}


def append(row: dict[str, Any]) -> None:
    for dest in (OUT_CSV, rb.EXP_ROOT / "bsc-results.csv"):
        new = not dest.exists()
        with dest.open("a", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in FIELDS})


class Host:
    def __init__(self, env: dict[str, str], slot: Path, cwd: Path):
        slot.mkdir(parents=True, exist_ok=True)
        e = dict(env)
        e["TEST_HOST_SLOT"] = str(slot)
        self.p = subprocess.Popen([str(HOST)], cwd=cwd, env=e, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.ready = self.p.stdout.readline().strip()
        self.pid = self.p.pid

    def run(self, artifact: Path, out: Path) -> dict[str, str]:
        self.p.stdin.write(f"run {artifact} {out}\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline().strip()
        kv = dict(re.findall(r"(\w+)=(\S+)", line))
        kv["raw"] = line
        return kv

    def alive(self) -> bool:
        return self.p.poll() is None

    def stop(self) -> None:
        try:
            self.p.stdin.write("quit\n")
            self.p.stdin.flush()
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()


def run_variant(name: str) -> None:
    spec = SPEC[name]
    cargo = db.BIN_DIR / spec["cargo"]
    variant = f"bsc_{name}"
    fixture = rb.EXP_ROOT / "fixtures" / variant
    target = rb.EXP_ROOT / "targets" / variant
    store = rb.EXP_ROOT / "d-store" / variant
    slot = rb.EXP_ROOT / "host-slots" / variant
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for stale in (target, store, slot):
        if stale.exists():
            shutil.rmtree(stale)
    count_log = LOG_DIR / f"{variant}.tsv"
    count_log.unlink(missing_ok=True)
    rt.write_manytests(fixture)
    rt.write_config(fixture, "")
    rt.set_toggle(fixture, edited=False)
    toolchain = rb.NIGHTLY_TOOLCHAIN if spec["nightly"] else rb.STABLE_TOOLCHAIN
    env = rb.base_env(toolchain)
    env.update(CARGO_TARGET_DIR=str(target), CARGO_LOG="cargo::compiler::fingerprint=info", CARGO_SLIM_D_STORE=str(store))
    if spec["nightly"]:
        env["RUSTC"] = str(NIGHTLY_RUSTC)
    if spec["driver"]:
        env.update(RUSTC_WRAPPER=str(DRIVER), RUSTC_SLIM_DRIVER_COUNT=str(count_log), RUSTC_SLIM_DRIVER_LOG=str(LOG_DIR / f"{variant}.driver.log"))
    else:
        env.update(RUSTC_WRAPPER=str(rb.SLIM_BIN), RUSTC_SLIM_CLEAN="0", RUSTC_SLIM_LOG=str(count_log))
    if spec["cargo"] == "cargo-patched":
        env["CARGO_SLIM_D"] = "1"
    if spec["host"]:
        env["RUSTFLAGS"] = "-C link-arg=-dynamiclib"
    subprocess.run([str(cargo), "generate-lockfile"], cwd=fixture, env=env, capture_output=True, check=False)
    host = Host(env, slot, fixture) if spec["host"] else None
    reference: dict[str, str] = {}
    rows: list[dict[str, Any]] = []

    def snap() -> dict[str, tuple[int, int, int]]:
        s = db.snapshot(target) if target.exists() else {}
        if slot.exists():
            s.update({"HOSTSLOT/" + k: v for k, v in db.snapshot(slot).items()})
        return s

    def one_step(cycle: int, step: str, prev_size: int) -> dict[str, Any]:
        before = snap()
        n0 = count_log.read_text().count("\tcompile\t") if count_log.exists() else 0
        t0 = time.perf_counter()
        extra: dict[str, str] = {}
        if host is None:
            proc = subprocess.run([str(cargo), "test", "--offline"], cwd=fixture, env=env, text=True, capture_output=True, check=False)
            out = proc.stdout + proc.stderr
            rc = proc.returncode
            wall = time.perf_counter() - t0
        else:
            proc = subprocess.run([str(cargo), "test", "--no-run", "--offline", "--message-format=json-render-diagnostics"], cwd=fixture, env=env, text=True, capture_output=True, check=False)
            exe = None
            for ln in proc.stdout.splitlines():
                try:
                    j = json.loads(ln)
                except ValueError:
                    continue
                if j.get("executable"):
                    exe = Path(j["executable"])
            out = proc.stderr
            rc = proc.returncode
            if exe is not None and rc == 0:
                outfile = LOG_DIR / f"{variant}-c{cycle:02d}-{step}.host.out"
                extra = host.run(exe, outfile)
                out += "\n" + (outfile.read_text(errors="replace") if outfile.exists() else "")
                rc = int(extra.get("code", "1"))
            wall = time.perf_counter() - t0
        after = snap()
        d = db.diff(before, after)
        n1 = count_log.read_text().count("\tcompile\t") if count_log.exists() else 0
        size = rb.du_bytes(target) + (rb.du_bytes(slot) if slot.exists() else 0)
        bin_path = db.test_binary(target)
        passed, failed = (sum(int(m) for m in re.findall(rf"(\d+) {w}", out)) for w in ("passed", "failed"))
        # Doc-tests report "0 passed" too; harmless for the sum.
        measured = rb.measure_dirs(target, None)
        row = {
            "variant": variant, "cycle": cycle, "step": step, "wall_s": f"{wall:.3f}", "rc": rc,
            "rustc_invocations": n1 - n0,
            "compiling_lines": len(re.findall(r"^\s*Compiling ", out, flags=re.M)),
            "dirty_units": len(re.findall(r"fingerprint dirty for", out)),
            "new_files": len(d["created"]), "new_inodes": len(d["new_inodes"]), "changed_mtime": len(d["changed_mtime"]),
            "deleted_files": len(d["deleted"]), "target_bytes": size, "growth_bytes": size - prev_size,
            "unit_files": measured["unit_files"],
            "object_files": sum(1 for p in after if p.endswith(".o")),
            "rcgu_objects": sum(1 for p in after if p.endswith(".rcgu.o")),
            "tests_passed": passed, "tests_failed": failed,
            "test_binary_sha8": db.sha8(bin_path), "binary_marker": db.marker_of(bin_path),
            "host_load_ms": extra.get("load_ms", ""), "host_run_ms": extra.get("run_ms", ""),
            "_names": db.names_hash(out), "_sha": db.sha8(bin_path),
        }
        fp_lines = [ln.split("fingerprint: ", 1)[-1][:200] for ln in out.splitlines() if "dirty:" in ln or "fingerprint dirty" in ln]
        with DIFF_JSONL.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"variant": variant, "cycle": cycle, "step": step, "created": d["created_detail"],
                                 "changed_mtime": d["changed_detail"], "deleted": d["deleted"][:15],
                                 "counts": {k: len(d[k]) for k in ("created", "deleted", "changed_mtime", "new_inodes")},
                                 "fingerprint_log": fp_lines[:12]}) + "\n")
        (LOG_DIR / f"{variant}-c{cycle:02d}-{step}.log").write_text(out, encoding="utf-8")
        return row

    try:
        rt.cap_check(variant, 0, 64 << 20, [target, fixture], f"before {variant}")
        row0 = one_step(0, "initial_A", 0)
        names0, sha0 = row0.pop("_names"), row0.pop("_sha")
        row0.update(names_match_original="orig", binary_sha_match_original="orig")
        append(row0)
        size = int(row0["target_bytes"])
        peak = size
        log = rb.log
        log(f"{variant} initial size={size} tests={row0['tests_passed']} sha={sha0} host={host.ready if host else '-'}")
        for cycle in range(1, CYCLES + 1):
            rt.cap_check(variant, cycle, 32 << 20, [target, fixture], f"before {variant} cycle {cycle}")
            for step, edited in (("after_edit", True), ("after_revert", False), ("idle_after_revert", False)):
                if step != "idle_after_revert":
                    rt.set_toggle(fixture, edited=edited)
                row = one_step(cycle, step, size)
                names, sha = row.pop("_names"), row.pop("_sha")
                row["names_match_original"] = "n/a" if edited else str(names == names0).lower()
                row["binary_sha_match_original"] = "n/a" if edited else str(sha == sha0).lower()
                if host is not None and not host.alive():
                    row["notes"] = "HOST DIED"
                append(row)
                size = int(row["target_bytes"])
                peak = max(peak, size)
                log(f"{variant} c{cycle} {step} size={size} rustc={row['rustc_invocations']} dirty={row['dirty_units']} new_files={row['new_files']} rcgu={row['rcgu_objects']} passed={row['tests_passed']} wall={row['wall_s']}")
        usage = rb.experiment_usage()
        rb.update_peak(usage["total"])
        log(f"{variant} done peak_target={peak} final_total={usage['total']} host_pid_same={host.pid if host else '-'}")
    finally:
        if host is not None:
            host.stop()


def main() -> int:
    meta = json.loads((rb.RESULTS_DIR / "meta.json").read_text(encoding="utf-8"))
    rb.registry_baseline = int(meta["registry_baseline_bytes"])
    names = sys.argv[1:]
    if not names or any(n not in SPEC for n in names):
        print(__doc__)
        return 2
    for n in names:
        run_variant(n)
    (rb.RESULTS_DIR / "peak-bsc.json").write_text(
        json.dumps({"peak_experiment_bytes": rb.peak_experiment_bytes, "enforcement_events": rb.enforcement_events, "finished": rb.tz_now()}, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
