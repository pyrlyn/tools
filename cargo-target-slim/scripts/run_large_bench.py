#!/usr/bin/env python3
"""Full build + tests of a real project (tokio or ripgrep) under disk-saving combinations.

The project source is never edited: every setting is passed through environment variables or
`--config` command-line overrides, and each combination gets its own CARGO_TARGET_DIR.
Usage:
  run_large_bench.py probe            # default config on ripgrep and tokio; picks the bigger footprint
  run_large_bench.py run <project>    # all combinations on that project
  run_large_bench.py swarfr <project> # swarfr (correct CLI) on the default target of that project
  run_large_bench.py toggle tokio     # toggle-edit loop on a COPY of the clone (the clone stays untouched)
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import run_bench as rb
import run_toggle_bench as rt

CLONES = rb.EXP_ROOT / "src-clones"
TARGETS = rb.EXP_ROOT / "targets-large"
BUILD_DIRS = rb.EXP_ROOT / "build-dirs-large"
SCCACHE_LARGE = rb.EXP_ROOT / "sccache-large"
OUT_CSV = rb.RESULTS_DIR / "large-results.csv"
SAMPLE_EVERY_S = 8.0
ABORT_FRACTION = 0.92  # abort a running build when the experiment total reaches 92% of the cap
TEST_TIMEOUT_S = 40 * 60

FIELDS = [
    "project", "config", "toolchain", "build_s", "test_s", "total_s", "build_rc", "test_rc",
    "tests_passed", "tests_failed", "peak_target_bytes", "final_target_bytes", "final_build_dir_bytes",
    "peak_total_bytes", "final_files", "test_binaries", "experiment_total_bytes", "sccache_bytes",
    "free_bytes", "under_1gb_peak", "notes",
]

PROJECTS: dict[str, dict[str, Any]] = {
    "tokio": {
        "args": ["-p", "tokio", "--features", "full", "--lib", "--tests", "--no-fail-fast"],
        "note": "cargo test -p tokio --features full --lib --tests (doctests excluded)",
    },
    "ripgrep": {
        "args": ["--workspace", "--no-fail-fast"],
        "note": "cargo test --workspace",
    },
}


@dataclass
class Config:
    name: str
    toolchain: str = rb.STABLE_TOOLCHAIN
    env: dict[str, str] = field(default_factory=dict)
    cargo_config: list[str] = field(default_factory=list)
    build_dir: bool = False
    sccache: bool = False
    wrapper: bool = False
    warm_of: str | None = None  # reuse the sccache of an earlier config


NIGHTLY = rb.NIGHTLY_TOOLCHAIN
SLIM = {"CARGO_INCREMENTAL": "0", "CARGO_PROFILE_DEV_DEBUG": "0"}

CONFIGS: list[Config] = [
    Config("default"),
    Config("incr_off", env={"CARGO_INCREMENTAL": "0"}),
    Config("deps_debug0", cargo_config=['profile.dev.package."*".debug=0']),
    Config("line_tables", env={"CARGO_PROFILE_DEV_DEBUG": "line-tables-only"}),
    Config("debug0", env={"CARGO_PROFILE_DEV_DEBUG": "0"}),
    Config("split_packed", env={"CARGO_PROFILE_DEV_SPLIT_DEBUGINFO": "packed"}),
    Config("split_off", env={"CARGO_PROFILE_DEV_SPLIT_DEBUGINFO": "off"}),
    Config("slim", env=dict(SLIM)),
    Config("slim_lt", env={"CARGO_INCREMENTAL": "0", "CARGO_PROFILE_DEV_DEBUG": "line-tables-only", "CARGO_PROFILE_DEV_SPLIT_DEBUGINFO": "off"}),
    Config("default_wrapper", wrapper=True),
    Config("slim_wrapper", env=dict(SLIM), wrapper=True),
    Config("slim_sccache_cold", env=dict(SLIM), sccache=True),
    Config("slim_sccache_warm", env=dict(SLIM), sccache=True),
    Config("nightly_builddir_slim", toolchain=NIGHTLY, env=dict(SLIM), build_dir=True),
]


def log(msg: str) -> None:
    rb.log(msg)


def project_dir(project: str) -> Path:
    return CLONES / project


def git_state(project: str) -> str:
    out = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=project_dir(project), text=True, capture_output=True, check=False
    ).stdout.strip().replace("\n", "; ")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project_dir(project), text=True, capture_output=True, check=False).stdout.strip()
    return f"HEAD={head} status=[{out}]"


def make_env(cfg: Config, target: Path, build_dir: Path) -> dict[str, str]:
    env = rb.base_env(cfg.toolchain)
    env["CARGO_TARGET_DIR"] = str(target)
    env.update(cfg.env)
    if cfg.build_dir:
        env["CARGO_BUILD_BUILD_DIR"] = str(build_dir)
    if cfg.sccache:
        env["RUSTC_WRAPPER"] = str(rb.SCCACHE)
        env["SCCACHE_DIR"] = str(SCCACHE_LARGE)
        env["SCCACHE_CACHE_SIZE"] = "10G"
    if cfg.wrapper:
        env["RUSTC_WRAPPER"] = str(rb.SLIM_BIN)
        logs = rb.EXP_ROOT / "slim-logs"
        logs.mkdir(parents=True, exist_ok=True)
        env["RUSTC_SLIM_LOG"] = str(logs / f"large_{cfg.name}.tsv")
    return env


class Sampler(threading.Thread):
    """Samples target/build-dir size while cargo runs and enforces the 50 GB cap in flight."""

    def __init__(self, proc: subprocess.Popen[str], target: Path, build_dir: Path | None, label: str) -> None:
        super().__init__(daemon=True)
        self.proc, self.target, self.build_dir, self.label = proc, target, build_dir, label
        self.peak_target = 0
        self.peak_total = 0
        self.aborted = False
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.wait(SAMPLE_EVERY_S):
            if self.proc.poll() is not None:
                break
            self.sample()

    def sample(self) -> None:
        t = rb.du_bytes(self.target) + (rb.du_bytes(self.build_dir) if self.build_dir else 0)
        self.peak_target = max(self.peak_target, t)
        usage = rb.experiment_usage()
        rb.update_peak(usage["total"])
        self.peak_total = max(self.peak_total, usage["total"])
        if usage["total"] > rb.CAP_BYTES * ABORT_FRACTION or usage["free"] < rb.MIN_FREE_BYTES:
            self.aborted = True
            rb.cap_log("enforce", usage, projected=usage["total"], action=f"in-flight abort of {self.label}", variant=self.label)
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def run_cargo(cfg: Config, project: str, env: dict[str, str], args: list[str], target: Path, build_dir: Path | None, label: str, timeout: float) -> tuple[float, int, str, int, bool]:
    cmd = rb.cargo_cmd(cfg.toolchain, *args)
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd, cwd=project_dir(project), env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    sampler = Sampler(proc, target, build_dir, label)
    sampler.start()
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        out += "\nTIMEOUT"
    sampler.stop.set()
    sampler.join(timeout=30)
    sampler.sample()
    elapsed = time.perf_counter() - t0
    (rb.EXP_ROOT / "large-logs").mkdir(exist_ok=True)
    (rb.EXP_ROOT / "large-logs" / f"{project}-{label}.log").write_text(out or "", encoding="utf-8")
    return elapsed, proc.returncode or 0, out or "", sampler.peak_target, sampler.aborted


def count_tests(out: str) -> tuple[int, int]:
    passed = sum(int(m) for m in re.findall(r"(\d+) passed", out))
    failed = sum(int(m) for m in re.findall(r"(\d+) failed", out))
    return passed, failed


def tree_stats(target: Path, build_dir: Path | None) -> tuple[int, int, int]:
    apparent, files, _ = rb.apparent_and_counts(target)
    bfiles = 0
    if build_dir:
        _, bfiles, _ = rb.apparent_and_counts(build_dir)
    execs = 0
    roots = [target / "debug" / "build"] + ([build_dir / "debug" / "build"] if build_dir else [])
    for root in roots:
        if not root.is_dir():
            continue
        for p in root.glob("*/*/out/*"):
            if p.is_file() and os.access(p, os.X_OK) and "." not in p.name:
                execs += 1
    for p in (target / "debug" / "deps").glob("*") if (target / "debug" / "deps").is_dir() else []:
        if p.is_file() and os.access(p, os.X_OK) and "." not in p.name:
            execs += 1
    return apparent, files + bfiles, execs


def append_row(row: dict[str, Any]) -> None:
    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    for dest in (OUT_CSV, rb.EXP_ROOT / "large-results.csv"):
        new = not dest.exists()
        with dest.open("a", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in FIELDS})


def run_config(project: str, cfg: Config, last_growth: int) -> int:
    target = TARGETS / project / cfg.name
    build_dir = BUILD_DIRS / project / cfg.name
    env = make_env(cfg, target, build_dir)
    cap_args = [x for c in cfg.cargo_config for x in ("--config", c)]
    keep = [target, build_dir]
    rt.cap_check(f"large-{project}-{cfg.name}", None, max(last_growth, 1 << 30), keep, f"before {project}/{cfg.name}")
    if cfg.name == "slim_sccache_cold" and SCCACHE_LARGE.exists():
        shutil.rmtree(SCCACHE_LARGE)  # a clean cache for the cold measurement (this job's own cache)
    if cfg.sccache or cfg.wrapper:
        SCCACHE_LARGE.mkdir(parents=True, exist_ok=True)
    spec = PROJECTS[project]
    bd = build_dir if cfg.build_dir else None
    rb.update_peak(rb.experiment_usage()["total"])

    b_s, b_rc, b_out, b_peak, b_abort = run_cargo(
        cfg, project, env, ["test", *spec["args"], *cap_args, "--no-run"], target, bd, f"{cfg.name}-build", 3600
    )
    t_s, t_rc, t_out, t_peak, t_abort = (0.0, -1, "", 0, False)
    if b_rc == 0 and not b_abort:
        t_s, t_rc, t_out, t_peak, t_abort = run_cargo(
            cfg, project, env, ["test", *spec["args"], *cap_args], target, bd, f"{cfg.name}-test", TEST_TIMEOUT_S
        )
    passed, failed = count_tests(t_out)
    final_target = rb.du_bytes(target)
    final_build = rb.du_bytes(build_dir) if cfg.build_dir else 0
    _, files, execs = tree_stats(target, bd)
    usage = rb.experiment_usage()
    rb.update_peak(usage["total"])
    peak_target = max(b_peak, t_peak, final_target + final_build)
    notes = []
    if b_abort or t_abort:
        notes.append("ABORTED by in-flight cap check")
    if b_rc != 0:
        notes.append("build failed: " + " ".join(b_out.strip().splitlines()[-2:])[:200])
    row = {
        "project": project, "config": cfg.name, "toolchain": cfg.toolchain,
        "build_s": f"{b_s:.1f}", "test_s": f"{t_s:.1f}", "total_s": f"{b_s + t_s:.1f}",
        "build_rc": b_rc, "test_rc": t_rc, "tests_passed": passed, "tests_failed": failed,
        "peak_target_bytes": peak_target, "final_target_bytes": final_target,
        "final_build_dir_bytes": final_build, "peak_total_bytes": usage["total"], "final_files": files,
        "test_binaries": execs, "experiment_total_bytes": usage["total"],
        "sccache_bytes": rb.du_bytes(SCCACHE_LARGE), "free_bytes": usage["free"],
        "under_1gb_peak": str(peak_target < 1_000_000_000 and t_rc == 0 and failed == 0).lower(),
        "notes": "; ".join(notes),
    }
    append_row(row)
    log(f"large {project}/{cfg.name}: build={b_s:.0f}s test={t_s:.0f}s rc={b_rc}/{t_rc} passed={passed} failed={failed} peak_target={peak_target} final={final_target}+{final_build} files={files}")
    return max(peak_target, final_target + final_build)


def init_globals() -> None:
    meta = json.loads((rb.RESULTS_DIR / "meta.json").read_text(encoding="utf-8"))
    rb.registry_baseline = int(meta["registry_baseline_bytes"])
    rb.peak_experiment_bytes = 0
    rb.EXP_ROOT.mkdir(parents=True, exist_ok=True)


def write_peak(phase: str, stopped: str | None = None) -> None:
    summary = {
        "phase": phase, "peak_experiment_bytes": rb.peak_experiment_bytes, "final_usage": rb.experiment_usage(),
        "enforcement_events": rb.enforcement_events, "finished": rb.tz_now(), "cap_bytes": rb.CAP_BYTES, "stopped": stopped,
    }
    (rb.RESULTS_DIR / f"peak-large-{phase}.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def cmd_probe() -> int:
    init_globals()
    last = 1 << 30
    for project in ("ripgrep", "tokio"):
        log(f"probe {project}: git before: {git_state(project)}")
        last = run_config(project, CONFIGS[0], last)
        log(f"probe {project}: git after: {git_state(project)}")
    write_peak("probe")
    return 0


def cmd_run(project: str) -> int:
    init_globals()
    log(f"large run {project}: git before: {git_state(project)}")
    last = 1 << 30
    for cfg in CONFIGS:
        if cfg.name == "default" and (TARGETS / project / "default").exists():
            log("default already measured by probe; skipping")
            continue
        last = run_config(project, cfg, last)
    log(f"large run {project}: git after: {git_state(project)}")
    write_peak(f"run-{project}")
    return 0


def cmd_swarfr(project: str) -> int:
    """swarfr with the right CLI on a finished default target: status, dry-run, real run, then rebuild+test."""
    init_globals()
    swarfr = rb.build_swarfr(estimate=200 << 20)
    if swarfr is None:
        raise SystemExit("swarfr binary unavailable")
    cfg = CONFIGS[0]
    target = TARGETS / project / "default"
    env = make_env(cfg, target, BUILD_DIRS / project / "default")
    tag = (target / "CACHEDIR.TAG").is_file()
    rows: list[str] = [f"CACHEDIR.TAG present={tag}"]
    before = rb.du_bytes(target)
    for label, args in (
        ("status", ["status", str(target)]),
        ("advise", ["advise", str(project_dir(project))]),
        ("dry-run", ["run", "--dry-run", "--min-age", "0", str(target)]),
    ):
        p = subprocess.run([str(swarfr), *args], text=True, capture_output=True, check=False)
        rows.append(f"{label}: exit={p.returncode} {(p.stdout + p.stderr).strip()[:1500]}")
    t0 = time.perf_counter()
    p = subprocess.run([str(swarfr), "run", "--min-age", "0", str(target)], text=True, capture_output=True, check=False)
    run_s = time.perf_counter() - t0
    after = rb.du_bytes(target)
    rows.append(f"run: exit={p.returncode} {run_s:.1f}s {(p.stdout + p.stderr).strip()[:1500]}")
    spec = PROJECTS[project]
    s, rc, out, _, _ = run_cargo(cfg, project, env, ["test", *spec["args"]], target, None, "swarfr-verify", TEST_TIMEOUT_S)
    passed, failed = count_tests(out)
    compiling = len(re.findall(r"^\s*Compiling ", out, flags=re.M))
    rows.append(f"verify: rc={rc} {s:.1f}s passed={passed} failed={failed} recompiled_units={compiling}")
    result = {
        "project": project, "target_before_bytes": before, "target_after_bytes": after,
        "saved_bytes": before - after, "details": rows, "finished": rb.tz_now(),
    }
    (rb.RESULTS_DIR / f"swarfr-{project}.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    log(f"swarfr {project}: {before} -> {after}\n" + "\n".join(rows))
    write_peak(f"swarfr-{project}")
    return 0


TOGGLE_CYCLES = 10
TOGGLE_CSV = rb.RESULTS_DIR / "large-toggle-results.csv"
TOGGLE_FIELDS = [
    "variant", "cycle", "step", "wall_s", "rc", "tests_passed", "tests_failed", "compiling_units",
    "target_bytes", "unit_files", "object_files", "incremental_bytes", "largest_binary_bytes",
    "experiment_total_bytes", "notes",
]
TOGGLE_VARIANTS = [
    ("tt_baseline", {}, "none"),
    ("tt_incremental_false", {"CARGO_INCREMENTAL": "0"}, "none"),
    ("tt_clean_p", {}, "clean_p"),
    ("tt_wrap_clean", {}, "wrap"),
]
TOGGLE_BLOCK = """
#[cfg(test)]
mod slim_toggle {
    const MARK: u32 = %d;
    #[test]
    fn marker() {
        assert!(MARK > 0);
    }
}
"""


def set_toggle_block(copy: Path, value: int) -> None:
    lib = copy / "tokio" / "src" / "lib.rs"
    text = lib.read_text(encoding="utf-8")
    idx = text.find("\n#[cfg(test)]\nmod slim_toggle")
    if idx != -1:
        text = text[:idx]
    lib.write_text(text.rstrip("\n") + "\n" + TOGGLE_BLOCK % value, encoding="utf-8")


def append_toggle(row: dict[str, Any]) -> None:
    for dest in (TOGGLE_CSV, rb.EXP_ROOT / "large-toggle-results.csv"):
        new = not dest.exists()
        with dest.open("a", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=TOGGLE_FIELDS)
            if new:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in TOGGLE_FIELDS})


def toggle_measure(target: Path) -> tuple[int, int, int, int, int]:
    build = target / "debug" / "build"
    unit_files = objs = largest = 0
    for p in build.rglob("*"):
        if p.is_file():
            unit_files += 1
            if p.name.endswith(".rcgu.o"):
                objs += 1
            if os.access(p, os.X_OK) and "." not in p.name:
                largest = max(largest, p.stat().st_size)
    return rb.du_bytes(target), unit_files, objs, rb.du_bytes(target / "debug" / "incremental"), largest


def cmd_toggle(project: str) -> int:
    if project != "tokio":
        raise SystemExit("toggle mode is implemented for tokio")
    init_globals()
    copy = CLONES / "tokio-edit"
    if not copy.exists():
        shutil.copytree(project_dir("tokio"), copy, ignore=shutil.ignore_patterns(".git", "target"))
        log("copied tokio clone to tokio-edit for the toggle loop (the clone itself is never edited)")
    last = 3 << 30
    for name, extra_env, mitigation in TOGGLE_VARIANTS:
        target = TARGETS / "tokio-toggle" / name
        cfg = Config(name, env=extra_env, wrapper=(mitigation == "wrap"))
        env = make_env(cfg, target, BUILD_DIRS / "tokio-toggle" / name)
        keep = [target]
        rt.cap_check(f"large-toggle-{name}", None, last, keep, f"before {name}")
        test_args = ["test", "-p", "tokio", "--features", "full", "--lib", "slim_toggle"]
        set_toggle_block(copy, 1)
        proc = subprocess.run(rb.cargo_cmd(cfg.toolchain, *test_args), cwd=copy, env=env, text=True, capture_output=True, check=False)
        log(f"{name}: warm-up rc={proc.returncode}")
        base_size = rb.du_bytes(target)
        for cycle in range(1, TOGGLE_CYCLES + 1):
            rt.cap_check(f"large-toggle-{name}", cycle, max(last // 4, 64 << 20), keep, f"before {name} cycle {cycle}")
            for step, value in (("after_edit", 2), ("after_revert", 1)):
                set_toggle_block(copy, value)
                t0 = time.perf_counter()
                proc = subprocess.run(rb.cargo_cmd(cfg.toolchain, *test_args), cwd=copy, env=env, text=True, capture_output=True, check=False)
                wall = time.perf_counter() - t0
                out = proc.stdout + proc.stderr
                passed, failed = count_tests(out)
                compiling = len(re.findall(r"^\s*Compiling tokio ", out, flags=re.M))
                note = ""
                if mitigation == "clean_p":
                    cp = subprocess.run(rb.cargo_cmd(cfg.toolchain, "clean", "-p", "tokio"), cwd=copy, env=env, text=True, capture_output=True, check=False)
                    note = f"clean -p rc={cp.returncode}"
                size, files, objs, incr, largest = toggle_measure(target)
                usage = rb.experiment_usage()
                rb.update_peak(usage["total"])
                append_toggle({
                    "variant": name, "cycle": cycle, "step": step, "wall_s": f"{wall:.2f}", "rc": proc.returncode,
                    "tests_passed": passed, "tests_failed": failed, "compiling_units": compiling, "target_bytes": size,
                    "unit_files": files, "object_files": objs, "incremental_bytes": incr, "largest_binary_bytes": largest,
                    "experiment_total_bytes": usage["total"], "notes": note,
                })
                log(f"{name} c{cycle} {step}: {wall:.1f}s rc={proc.returncode} passed={passed} target={size} files={files} objs={objs} incr={incr}")
        last = max(last, rb.du_bytes(target) - base_size)
    log(f"toggle tokio clone git status: {git_state('tokio')}")
    write_peak("toggle-tokio")
    return 0


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "probe":
        return cmd_probe()
    if mode == "run" and len(sys.argv) > 2 and sys.argv[2] in PROJECTS:
        return cmd_run(sys.argv[2])
    if mode == "toggle" and len(sys.argv) > 2:
        return cmd_toggle(sys.argv[2])
    if mode == "swarfr" and len(sys.argv) > 2 and sys.argv[2] in PROJECTS:
        return cmd_swarfr(sys.argv[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
