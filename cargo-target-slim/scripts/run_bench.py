#!/usr/bin/env python3
"""Measure how Cargo test builds grow target/ and how mitigations change that.

Lookup-and-measure only for this workspace fixture. Experiment artifacts live
under ~/Grok/cargo-target-slim-exp (not /tmp). A 50 GB hard cap covers those
artifacts, the experiment sccache dir, registry growth vs the start baseline,
and a RAM disk if one is used (this harness does not create a RAM disk).
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Mapping

# 50 GB SI hard cap (stricter than 50 GiB).
CAP_BYTES = 50_000_000_000
# Stop the whole job if the Mac has less than 20 GiB free.
MIN_FREE_BYTES = 20 * 1024 * 1024 * 1024
ITERATIONS = 20

HOME = Path.home()
REPO_ROOT = Path(__file__).resolve().parents[1]  # cargo-target-slim/
EXP_ROOT = HOME / "Grok" / "cargo-target-slim-exp"
RESULTS_DIR = REPO_ROOT / "results"
FIXTURE_TEMPLATE = REPO_ROOT / "fixture"
SWARFR_SRC = HOME / "GitHub" / "listepo" / "apps" / "swarfr"

CARGO_SWEEP = Path.home() / ".local/share/mise/installs/cargo-cargo-sweep/0.8.0/bin/cargo-sweep"
SCCACHE = Path.home() / ".local/share/mise/installs/sccache/latest/sccache-v0.18.0-aarch64-apple-darwin/sccache"
CARGO_BIN = Path.home() / ".cargo/bin/cargo"
STABLE_TOOLCHAIN = "1.100.0"
NIGHTLY_TOOLCHAIN = "nightly-2026-11-24"
DEFAULT_PATH = (
    "/Users/listepo/.cargo/bin:"
    "/Users/listepo/.local/share/mise/installs/cargo-cargo-sweep/0.8.0/bin:"
    "/Users/listepo/.local/share/mise/installs/sccache/latest/sccache-v0.18.0-aarch64-apple-darwin:"
    "/opt/homebrew/bin:"
    "/usr/bin:/bin:/usr/sbin:/sbin"
)

CSV_FIELDS = [
    "variant",
    "iteration",
    "phase",
    "wall_build_s",
    "wall_test_s",
    "wall_total_s",
    "target_bytes",
    "target_apparent_bytes",
    "build_dir_bytes",
    "deps_files",
    "deps_executables",
    "deps_bytes",
    "unit_dirs",
    "unit_files",
    "unit_executables",
    "unit_bytes",
    "incremental_bytes",
    "experiment_total_bytes",
    "registry_delta_bytes",
    "sccache_bytes",
    "free_bytes",
    "notes",
]

# Never deleted by cap enforcement: logs, helper binaries and cloned source trees.
PROTECTED_NAMES = {"cap-log.jsonl", "run.log", "results.csv", "fixture-src", "slim-bin", "swarfr-bin", "src-clones"}
SLIM_BIN = EXP_ROOT / "slim-bin" / "rustc-slim"

peak_experiment_bytes = 0
enforcement_events: list[dict[str, Any]] = []
registry_baseline = 0
stop_requested = False


def tz_now() -> str:
    # Europe/Kiev is UTC+2 in late November (EET).
    return datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(f"[{tz_now()}] {msg}", flush=True)


def run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    log("$ " + " ".join(cmd) + (f"  (cwd={cwd})" if cwd else ""))
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        check=check,
        text=True,
        capture_output=capture,
    )


def du_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    proc = subprocess.run(
        ["du", "-sk", str(path)],
        check=True,
        text=True,
        capture_output=True,
    )
    return int(proc.stdout.split()[0]) * 1024


def apparent_and_counts(path: Path) -> tuple[int, int, int]:
    """Return (apparent_bytes, file_count, executable_count) under path."""
    if not path.exists():
        return 0, 0, 0
    total = 0
    files = 0
    execs = 0
    for root, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in {".git"}]
        for name in filenames:
            p = Path(root) / name
            try:
                st = p.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            files += 1
            total += st.st_size
            mode = st.st_mode
            if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH) and name.count(".") == 0:
                execs += 1
    return total, files, execs


def free_bytes(mount: str = "/") -> int:
    proc = subprocess.run(["df", "-k", mount], check=True, text=True, capture_output=True)
    line = proc.stdout.strip().splitlines()[1]
    return int(line.split()[3]) * 1024


def dir_size_sum(paths: list[Path]) -> int:
    return sum(du_bytes(p) for p in paths if p.exists())


def experiment_usage(sccache_dir: Path | None = None) -> dict[str, int]:
    # Everything this job created under EXP_ROOT, plus registry growth.
    exp = du_bytes(EXP_ROOT)
    sccache_bytes = du_bytes(sccache_dir) if sccache_dir is not None else du_bytes(EXP_ROOT / "sccache")
    registry_now = du_bytes(HOME / ".cargo" / "registry")
    registry_delta = max(0, registry_now - registry_baseline)
    # registry lives outside EXP_ROOT; count only the delta toward the cap.
    # If sccache_dir is inside EXP_ROOT it is already in `exp`.
    sccache_outside = 0
    if sccache_dir is not None and sccache_dir.exists():
        try:
            sccache_dir.resolve().relative_to(EXP_ROOT.resolve())
        except ValueError:
            sccache_outside = sccache_bytes
    total = exp + registry_delta + sccache_outside
    return {
        "experiment_root": exp,
        "sccache": sccache_bytes,
        "registry_now": registry_now,
        "registry_delta": registry_delta,
        "total": total,
        "free": free_bytes(),
    }


def update_peak(total: int) -> None:
    global peak_experiment_bytes
    if total > peak_experiment_bytes:
        peak_experiment_bytes = total


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def cap_log(
    event: str,
    usage: dict[str, int],
    *,
    estimate: int = 0,
    projected: int = 0,
    action: str = "",
    variant: str = "",
    iteration: int | None = None,
) -> None:
    row = {
        "time": tz_now(),
        "event": event,
        "variant": variant,
        "iteration": iteration,
        "current_bytes": usage["total"],
        "experiment_root_bytes": usage["experiment_root"],
        "registry_delta_bytes": usage["registry_delta"],
        "sccache_bytes": usage["sccache"],
        "estimate_bytes": estimate,
        "projected_bytes": projected,
        "cap_bytes": CAP_BYTES,
        "free_bytes": usage["free"],
        "action": action,
        "peak_bytes": peak_experiment_bytes,
    }
    append_jsonl(RESULTS_DIR / "cap-log.jsonl", row)
    append_jsonl(EXP_ROOT / "cap-log.jsonl", row)
    log(
        f"CAP {event}: current={usage['total']} estimate={estimate} "
        f"projected={projected} cap={CAP_BYTES} free={usage['free']} action={action!r}"
    )
    if event in {"enforce", "stop"}:
        enforcement_events.append(row)


def clean_job_artifacts(*, keep_targets: list[Path] | None = None, reason: str) -> None:
    """Delete this job's own build artifacts. Keep result logs and the fixture sources."""
    keep = {p.resolve() for p in (keep_targets or [])}
    removed: list[str] = []
    for child in EXP_ROOT.iterdir():
        if child.name in PROTECTED_NAMES or child.name.endswith((".csv", ".json", ".jsonl", ".log")):
            continue
        if child.resolve() in keep:
            continue
        # Keep the current variant's target only if listed; drop completed variants,
        # sccache, and the swarfr build dir when we have to free space.
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
            removed.append(str(child))
        elif child.is_file() and child.suffix in {".lock", ".tmp"}:
            child.unlink(missing_ok=True)
            removed.append(str(child))
    log(f"cleaned job artifacts ({reason}): {removed}")


def check_cap(
    *,
    variant: str,
    iteration: int | None,
    estimate: int,
    keep_targets: list[Path] | None = None,
    stage: str,
) -> dict[str, int]:
    if stop_requested:
        raise SystemExit("stopped by signal")
    usage = experiment_usage()
    update_peak(usage["total"])
    projected = usage["total"] + max(0, estimate)
    action = "ok"
    event = "check"
    if usage["free"] < MIN_FREE_BYTES:
        action = "stop: free disk below 20 GiB"
        cap_log("stop", usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=iteration)
        raise SystemExit(action)
    if projected > CAP_BYTES or usage["total"] > CAP_BYTES:
        event = "enforce"
        action = f"projected over 50 GB cap at {stage}; cleaning this job's own artifacts"
        cap_log(event, usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=iteration)
        clean_job_artifacts(keep_targets=keep_targets, reason=action)
        usage = experiment_usage()
        update_peak(usage["total"])
        projected = usage["total"] + max(0, estimate)
        if usage["total"] > CAP_BYTES or projected > CAP_BYTES:
            action = "stop: still over 50 GB cap after cleaning job artifacts"
            cap_log("stop", usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=iteration)
            raise SystemExit(action)
        cap_log(
            "check",
            usage,
            estimate=estimate,
            projected=projected,
            action="continuing after cleanup",
            variant=variant,
            iteration=iteration,
        )
        return usage
    cap_log(event, usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=iteration)
    return usage


def base_env(toolchain: str) -> dict[str, str]:
    env = {
        "HOME": str(HOME),
        "USER": os.environ.get("USER", "listepo"),
        "PATH": DEFAULT_PATH,
        "CARGO_HOME": str(HOME / ".cargo"),
        "RUSTUP_HOME": str(HOME / ".rustup"),
        "RUSTUP_TOOLCHAIN": toolchain,
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TERM": os.environ.get("TERM", "xterm-256color"),
    }
    # Do not inherit CI: Cargo 1.99+ disables incremental when CI is set.
    return env


def cargo_cmd(toolchain: str, *args: str) -> list[str]:
    return [str(CARGO_BIN), f"+{toolchain}", *args]


def write_fixture(dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    (dest / "Cargo.toml").write_text(
        """[workspace]
resolver = \"2\"
members = [\"core\", \"util\", \"app\"]
""",
        encoding="utf-8",
    )
    (dest / "Cargo.lock").write_text("", encoding="utf-8")  # cargo will fill it
    (dest / ".gitignore").write_text("target/\n", encoding="utf-8")

    core = dest / "core"
    (core / "src").mkdir(parents=True)
    (core / "Cargo.toml").write_text(
        """[package]
name = \"core\"
version = \"0.1.0\"
edition = \"2021\"
""",
        encoding="utf-8",
    )
    (core / "src" / "lib.rs").write_text(
        """pub const ITER: u32 = 1;

pub fn stamp(name: &str) -> String {
    format!("{name}-iter-{ITER}")
}

pub fn add(a: u32, b: u32) -> u32 {
    a.wrapping_add(b).wrapping_add(ITER)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stamp_contains_iter() {
        let s = stamp("core");
        assert!(s.ends_with(&format!("iter-{ITER}")));
    }

    #[test]
    fn add_tracks_iter() {
        assert_eq!(add(2, 3), 5 + ITER);
    }
}
""",
        encoding="utf-8",
    )

    util = dest / "util"
    (util / "src").mkdir(parents=True)
    (util / "Cargo.toml").write_text(
        """[package]
name = \"util\"
version = \"0.1.0\"
edition = \"2021\"

[dependencies]
anyhow = \"1\"
core = { path = \"../core\" }
""",
        encoding="utf-8",
    )
    (util / "src" / "lib.rs").write_text(
        """pub fn labeled(name: &str) -> anyhow::Result<String> {
    Ok(core::stamp(name))
}

pub fn total(xs: &[u32]) -> u32 {
    xs.iter().copied().fold(0, core::add)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn labeled_ok() {
        let s = labeled("util").unwrap();
        assert!(s.contains("util"));
        assert!(s.contains(&core::ITER.to_string()));
    }

    #[test]
    fn total_grows_with_iter() {
        assert_eq!(total(&[1, 2]), core::add(core::add(0, 1), 2));
    }
}
""",
        encoding="utf-8",
    )

    app = dest / "app"
    (app / "src").mkdir(parents=True)
    (app / "tests").mkdir(parents=True)
    (app / "Cargo.toml").write_text(
        """[package]
name = \"app\"
version = \"0.1.0\"
edition = \"2021\"

[dependencies]
core = { path = \"../core\" }
serde = { version = \"1\", features = [\"derive\"] }
util = { path = \"../util\" }
""",
        encoding="utf-8",
    )
    (app / "src" / "lib.rs").write_text(
        """use serde::{Deserialize, Serialize};

#[derive(Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct Record {
    pub name: String,
    pub iter: u32,
}

pub fn record(name: &str) -> Record {
    Record {
        name: util::labeled(name).expect("label"),
        iter: core::ITER,
    }
}

pub fn run() -> String {
    let rec = record("app");
    format!("{}:{}", rec.name, rec.iter)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn record_iter_matches() {
        let rec = record("unit");
        assert_eq!(rec.iter, core::ITER);
        assert!(rec.name.contains("unit"));
    }
}
""",
        encoding="utf-8",
    )
    (app / "src" / "main.rs").write_text(
        """fn main() {
    println!("{}", app::run());
}
""",
        encoding="utf-8",
    )
    (app / "tests" / "integration.rs").write_text(
        """#[test]
fn integration_run_mentions_iter() {
    let out = app::run();
    assert!(out.contains(&core::ITER.to_string()));
}

#[test]
fn integration_record_fields() {
    let rec = app::record("itest");
    assert_eq!(rec.iter, core::ITER);
    assert!(rec.name.contains("itest"));
}
""",
        encoding="utf-8",
    )


def apply_edit(fixture: Path, iteration: int) -> None:
    """Change library code and tests so rustc emits new test binary hashes."""
    lib = fixture / "core" / "src" / "lib.rs"
    text = lib.read_text(encoding="utf-8")
    # Replace the const and keep tests in sync via ITER.
    old = "pub const ITER: u32 = "
    start = text.index(old) + len(old)
    end = text.index(";", start)
    text = text[:start] + str(iteration) + text[end:]
    lib.write_text(text, encoding="utf-8")
    integ = fixture / "app" / "tests" / "integration.rs"
    itext = integ.read_text(encoding="utf-8")
    marker = "// unique-token: "
    if marker in itext:
        pre, rest = itext.split(marker, 1)
        nl = rest.find("\n")
        itext = pre + marker + f"iter-{iteration}" + (rest[nl:] if nl >= 0 else "")
    else:
        itext += f"\n{marker}iter-{iteration}\n"
    integ.write_text(itext, encoding="utf-8")


def profile_config(kind: str) -> str:
    if kind == "line_tables":
        return """
[profile.dev]
debug = \"line-tables-only\"
split-debuginfo = \"unpacked\"

[profile.dev.package.\"*\"]
debug = 0
"""
    if kind == "incremental_false":
        return """
[profile.dev]
incremental = false
"""
    return ""


def write_extra_config(fixture: Path, body: str) -> None:
    cargo_dir = fixture / ".cargo"
    if not body.strip():
        cfg = cargo_dir / "config.toml"
        if cfg.exists():
            cfg.unlink()
        return
    cargo_dir.mkdir(exist_ok=True)
    (cargo_dir / "config.toml").write_text(body, encoding="utf-8")


@dataclass
class Variant:
    name: str
    toolchain: str
    kind: str  # baseline, sweep_stamp, fingerprint_gc, clean_p, incremental_false, line_tables, sccache, nightly, swarfr


VARIANTS: list[Variant] = [
    Variant("baseline", STABLE_TOOLCHAIN, "baseline"),
    Variant("sweep_stamp", STABLE_TOOLCHAIN, "sweep_stamp"),
    Variant("fingerprint_gc", STABLE_TOOLCHAIN, "fingerprint_gc"),
    Variant("clean_p", STABLE_TOOLCHAIN, "clean_p"),
    Variant("incremental_false", STABLE_TOOLCHAIN, "incremental_false"),
    Variant("line_tables", STABLE_TOOLCHAIN, "line_tables"),
    Variant("sccache", STABLE_TOOLCHAIN, "sccache"),
    Variant("nightly_builddir_gc", NIGHTLY_TOOLCHAIN, "nightly"),
    Variant("swarfr", STABLE_TOOLCHAIN, "swarfr"),
]


WRAPPER_VARIANTS: list[Variant] = [
    Variant("wb_baseline", STABLE_TOOLCHAIN, "baseline"),
    Variant("wb_incremental_false", STABLE_TOOLCHAIN, "incremental_false"),
    Variant("wb_clean_p", STABLE_TOOLCHAIN, "clean_p"),
    Variant("wb_wrap_clean", STABLE_TOOLCHAIN, "wrap_clean"),
    Variant("wb_wrap_reuse", STABLE_TOOLCHAIN, "wrap_reuse"),
    Variant("wb_swarfr", STABLE_TOOLCHAIN, "swarfr"),
]


def apply_wrapper_env(kind: str, name: str, env: dict[str, str]) -> None:
    """Set rustc-slim env for the wrapper variants (RUSTC_WRAPPER is read by cargo as build.rustc-wrapper)."""
    if kind not in {"wrap_clean", "wrap_reuse"}:
        return
    env["RUSTC_WRAPPER"] = str(SLIM_BIN)
    log_dir = EXP_ROOT / "slim-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    env["RUSTC_SLIM_LOG"] = str(log_dir / f"{name}.tsv")
    if kind == "wrap_reuse":
        env["RUSTC_SLIM_REUSE"] = "1"
        env["RUSTC_SLIM_CACHE"] = str(EXP_ROOT / "slim-cache" / name)


def make_variant_env(variant: Variant, target_dir: Path, build_dir: Path, sccache_dir: Path) -> dict[str, str]:
    env = base_env(variant.toolchain)
    env["CARGO_TARGET_DIR"] = str(target_dir)
    if variant.kind == "nightly":
        env["CARGO_BUILD_BUILD_DIR"] = str(build_dir)
    if variant.kind == "sccache":
        env["RUSTC_WRAPPER"] = str(SCCACHE)
        env["SCCACHE_DIR"] = str(sccache_dir)
        env["SCCACHE_CACHE_SIZE"] = "10G"
    if variant.kind == "incremental_false":
        env["CARGO_INCREMENTAL"] = "0"
    apply_wrapper_env(variant.kind, variant.name, env)
    return env


def collect_used_artifacts(env: Mapping[str, str], fixture: Path, toolchain: str) -> set[Path]:
    proc = subprocess.run(
        cargo_cmd(toolchain, "test", "--workspace", "--message-format=json", "--frozen"),
        cwd=fixture,
        env=dict(env),
        check=False,
        text=True,
        capture_output=True,
    )
    used: set[Path] = set()
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("reason") != "compiler-artifact":
            continue
        for key in ("filenames",):
            for item in msg.get(key) or []:
                used.add(Path(item))
        exe = msg.get("executable")
        if exe:
            used.add(Path(exe))
    return used


def fingerprint_gc(target_dir: Path, used: set[Path]) -> str:
    used_resolved: set[Path] = set()
    for p in used:
        try:
            used_resolved.add(p.resolve())
        except OSError:
            used_resolved.add(p)

    removed_files = 0
    removed_units = 0
    freed = 0

    deps = target_dir / "debug" / "deps"
    if deps.is_dir():
        for p in list(deps.iterdir()):
            if not p.is_file():
                continue
            try:
                resolved = p.resolve()
            except OSError:
                resolved = p
            if resolved in used_resolved or p in used:
                continue
            if p.name in {".cargo-lock", "CACHEDIR.TAG"}:
                continue
            try:
                sz = p.stat().st_size
                p.unlink()
                removed_files += 1
                freed += sz
            except OSError as exc:
                log(f"fingerprint_gc skip {p}: {exc}")

    # Cargo 1.100 layout v2: each build unit is debug/build/<package>/<hash>/.
    for root in iter_intermediate_roots(target_dir, None):
        if root.name != "build":
            continue
        for pkg in list(root.iterdir()):
            if not pkg.is_dir():
                continue
            for unit in list(pkg.iterdir()):
                if not unit.is_dir():
                    continue
                keep = False
                for f in unit.rglob("*"):
                    if not f.is_file():
                        continue
                    try:
                        resolved = f.resolve()
                    except OSError:
                        resolved = f
                    if resolved in used_resolved or f in used:
                        keep = True
                        break
                if keep:
                    continue
                try:
                    sz = du_bytes(unit)
                    shutil.rmtree(unit)
                    removed_units += 1
                    freed += sz
                except OSError as exc:
                    log(f"fingerprint_gc skip unit {unit}: {exc}")
    return (
        f"removed_files={removed_files} removed_units={removed_units} "
        f"on_disk_freed={freed}"
    )


def sweep_between(env: Mapping[str, str], fixture: Path, first: bool) -> str:
    if not CARGO_SWEEP.is_file():
        return "cargo-sweep missing"
    if first:
        proc = subprocess.run(
            [str(CARGO_SWEEP), "sweep", "--stamp"],
            cwd=fixture,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
        )
        return f"stamp exit={proc.returncode} {proc.stdout.strip()} {proc.stderr.strip()}"
    # Remove artifacts unused since the previous stamp, then stamp again.
    proc_file = subprocess.run(
        [str(CARGO_SWEEP), "sweep", "--file"],
        cwd=fixture,
        env=dict(env),
        text=True,
        capture_output=True,
        check=False,
    )
    proc_stamp = subprocess.run(
        [str(CARGO_SWEEP), "sweep", "--stamp"],
        cwd=fixture,
        env=dict(env),
        text=True,
        capture_output=True,
        check=False,
    )
    return (
        f"file exit={proc_file.returncode} {proc_file.stdout.strip()} {proc_file.stderr.strip()} | "
        f"stamp exit={proc_stamp.returncode}"
    )


def clean_packages(env: Mapping[str, str], fixture: Path, toolchain: str) -> str:
    proc = subprocess.run(
        cargo_cmd(toolchain, "clean", "-p", "core", "-p", "util", "-p", "app"),
        cwd=fixture,
        env=dict(env),
        text=True,
        capture_output=True,
        check=False,
    )
    return f"exit={proc.returncode} {proc.stdout.strip()} {proc.stderr.strip()}"


def nightly_gc(env: Mapping[str, str], fixture: Path) -> str:
    proc = subprocess.run(
        cargo_cmd(NIGHTLY_TOOLCHAIN, "clean", "-Zgc", "gc"),
        cwd=fixture,
        env=dict(env),
        text=True,
        capture_output=True,
        check=False,
    )
    return f"exit={proc.returncode} {proc.stdout.strip()} {proc.stderr.strip()}"


def find_swarfr() -> Path | None:
    candidates = [
        EXP_ROOT / "swarfr-bin" / "swarfr",
        SWARFR_SRC / "target" / "release" / "swarfr",
    ]
    for p in candidates:
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def build_swarfr(estimate: int) -> Path | None:
    existing = find_swarfr()
    if existing is not None:
        return existing
    if not (SWARFR_SRC / "Cargo.toml").is_file():
        log("swarfr sources not found; skipping build")
        return None
    dest_dir = EXP_ROOT / "swarfr-bin"
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = EXP_ROOT / "swarfr-build"
    check_cap(variant="swarfr-build", iteration=None, estimate=estimate, keep_targets=[target], stage="before swarfr build")
    env = base_env(STABLE_TOOLCHAIN)
    env["CARGO_TARGET_DIR"] = str(target)
    proc = subprocess.run(
        cargo_cmd(STABLE_TOOLCHAIN, "build", "--release", "--locked", "--bin", "swarfr"),
        cwd=SWARFR_SRC,
        env=env,
        text=True,
        check=False,
    )
    built = target / "release" / "swarfr"
    if proc.returncode != 0 or not built.is_file():
        log(f"swarfr build failed exit={proc.returncode}")
        return None
    shutil.copy2(built, dest_dir / "swarfr")
    return dest_dir / "swarfr"


def run_swarfr(swarfr: Path, target_dir: Path) -> str:
    """Run swarfr the documented way: `swarfr status|run <dir>`.

    swarfr accepts a cargo target dir itself, but only recognises it when `CACHEDIR.TAG` is
    present. Cargo writes that file only when it creates the target dir; the first run of this
    harness pre-created the directory, so the tag was missing and swarfr reported
    "no cargo target dirs found". The swarfr variant therefore lets cargo create its target.
    Default passes are lossless (compress/dedupe) and are gated by --min-age (3600 s) and
    --min-size, so a fresh target is mostly left alone; the report shows exactly that.
    """
    outputs: list[str] = []
    for args in (["status", str(target_dir)], ["run", str(target_dir), "--min-age", "0"]):
        proc = subprocess.run([str(swarfr), *args], text=True, capture_output=True, check=False)
        out = (proc.stdout + "\n" + proc.stderr).strip().replace("\n", " | ")
        outputs.append(f"{args[0]} exit={proc.returncode} {out[:300]}")
    return " || ".join(outputs)


def iter_intermediate_roots(target_dir: Path, build_dir: Path | None) -> list[Path]:
    """Return layout-v1 deps/ and layout-v2 build/ directories that exist."""
    bases = [target_dir]
    if build_dir is not None:
        bases.append(build_dir)
    roots: list[Path] = []
    seen: set[Path] = set()
    for base in bases:
        for name in ("deps", "build"):
            path = base / "debug" / name
            try:
                resolved = path.resolve() if path.exists() else path
            except OSError:
                resolved = path
            if path.is_dir() and resolved not in seen:
                roots.append(path)
                seen.add(resolved)
    return roots


def count_unit_dirs(build_root: Path) -> int:
    # debug/build/<package>/<hash>/
    n = 0
    if not build_root.is_dir() or build_root.name != "build":
        return 0
    for pkg in build_root.iterdir():
        if not pkg.is_dir():
            continue
        for unit in pkg.iterdir():
            if unit.is_dir():
                n += 1
    return n


def measure_dirs(target_dir: Path, build_dir: Path | None) -> dict[str, int]:
    incremental = target_dir / "debug" / "incremental"
    if build_dir is not None:
        b_inc = build_dir / "debug" / "incremental"
        if b_inc.exists():
            incremental = b_inc
    roots = iter_intermediate_roots(target_dir, build_dir)
    deps_root = None
    unit_root = None
    for root in roots:
        if root.name == "deps":
            deps_root = root
        elif root.name == "build":
            unit_root = root
    deps_apparent, deps_files, deps_execs = apparent_and_counts(deps_root) if deps_root else (0, 0, 0)
    unit_apparent, unit_files, unit_execs = apparent_and_counts(unit_root) if unit_root else (0, 0, 0)
    return {
        "target_bytes": du_bytes(target_dir),
        "target_apparent_bytes": apparent_and_counts(target_dir)[0],
        "build_dir_bytes": du_bytes(build_dir) if build_dir is not None else 0,
        "deps_files": deps_files,
        "deps_executables": deps_execs,
        "deps_bytes": du_bytes(deps_root) if deps_root else 0,
        "deps_apparent_bytes": deps_apparent,
        "unit_dirs": count_unit_dirs(unit_root) if unit_root else 0,
        "unit_files": unit_files,
        "unit_executables": unit_execs,
        "unit_bytes": du_bytes(unit_root) if unit_root else 0,
        "unit_apparent_bytes": unit_apparent,
        "incremental_bytes": du_bytes(incremental),
    }


def append_result(row: dict[str, Any]) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = RESULTS_DIR / "results.csv"
    exp_csv = EXP_ROOT / "results.csv"
    for dest in (csv_path, exp_csv):
        new = not dest.exists()
        with dest.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
            if new:
                writer.writeheader()
            writer.writerow({k: row.get(k, "") for k in CSV_FIELDS})


def cargo_timed(
    env: Mapping[str, str],
    fixture: Path,
    toolchain: str,
    args: list[str],
) -> tuple[float, int, str]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        cargo_cmd(toolchain, *args),
        cwd=fixture,
        env=dict(env),
        text=True,
        capture_output=True,
        check=False,
    )
    elapsed = time.perf_counter() - t0
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    note = tail[-1] if tail else ""
    if proc.returncode != 0:
        log(f"command failed exit={proc.returncode}: {note}")
        # Keep going only if it's a test failure we caused; otherwise record and raise.
        err = (proc.stdout or "") + "\n" + (proc.stderr or "")
        log(err[-4000:])
    return elapsed, proc.returncode, note


def apply_mitigation(
    variant: Variant,
    env: Mapping[str, str],
    fixture: Path,
    target_dir: Path,
    first: bool,
    swarfr: Path | None,
) -> str:
    if variant.kind == "sweep_stamp":
        return sweep_between(env, fixture, first=first)
    if variant.kind == "fingerprint_gc":
        used = collect_used_artifacts(env, fixture, variant.toolchain)
        return fingerprint_gc(target_dir, used)
    if variant.kind == "clean_p":
        return clean_packages(env, fixture, variant.toolchain)
    if variant.kind == "nightly":
        return nightly_gc(env, fixture)
    if variant.kind == "swarfr":
        if swarfr is None:
            return "swarfr unavailable"
        return run_swarfr(swarfr, target_dir)
    return ""


def run_variant(variant: Variant, last_growth: int, swarfr: Path | None) -> int:
    """Run one variant. Returns observed max per-iteration growth in bytes."""
    fixture = EXP_ROOT / "fixtures" / variant.name
    target_dir = EXP_ROOT / "targets" / variant.name
    build_dir = EXP_ROOT / "build-dirs" / variant.name
    sccache_dir = EXP_ROOT / "sccache"
    write_fixture(fixture)
    write_extra_config(fixture, profile_config(variant.kind))
    apply_edit(fixture, 1)
    env = make_variant_env(variant, target_dir, build_dir, sccache_dir)
    if variant.kind != "swarfr":
        # For swarfr cargo must create the target dir itself so it writes CACHEDIR.TAG.
        target_dir.mkdir(parents=True, exist_ok=True)
    if variant.kind == "nightly":
        build_dir.mkdir(parents=True, exist_ok=True)
    if variant.kind == "sccache":
        sccache_dir.mkdir(parents=True, exist_ok=True)

    # First cargo generate-lockfile / fetch, counted toward cap but not the 20 iters.
    check_cap(
        variant=variant.name,
        iteration=0,
        estimate=max(last_growth, 0) * ITERATIONS,
        keep_targets=[target_dir, build_dir, fixture],
        stage=f"before {variant.name} loop",
    )
    lock_s, lock_rc, lock_note = cargo_timed(
        env, fixture, variant.toolchain, ["generate-lockfile"]
    )
    log(f"generate-lockfile {lock_s:.2f}s rc={lock_rc} {lock_note}")
    if variant.kind == "sweep_stamp":
        log(sweep_between(env, fixture, first=True))

    prev_total = experiment_usage()["total"]
    max_growth = 0
    for i in range(1, ITERATIONS + 1):
        remaining = ITERATIONS - i + 1
        estimate = max(last_growth, max_growth, 0) * remaining
        check_cap(
            variant=variant.name,
            iteration=i,
            estimate=estimate,
            keep_targets=[target_dir, build_dir, fixture],
            stage=f"before {variant.name} iter {i}",
        )
        apply_edit(fixture, i)
        build_s, build_rc, build_note = cargo_timed(
            env, fixture, variant.toolchain, ["build", "--workspace"]
        )
        test_s, test_rc, test_note = cargo_timed(
            env, fixture, variant.toolchain, ["test", "--workspace"]
        )
        notes = f"build_rc={build_rc} test_rc={test_rc} {build_note} | {test_note}"
        if build_rc != 0 or test_rc != 0:
            notes += " FAIL"
        measured = measure_dirs(target_dir, build_dir if variant.kind == "nightly" else None)
        usage = experiment_usage(sccache_dir if variant.kind == "sccache" else None)
        update_peak(usage["total"])
        row = {
            "variant": variant.name,
            "iteration": i,
            "phase": "after_test",
            "wall_build_s": f"{build_s:.3f}",
            "wall_test_s": f"{test_s:.3f}",
            "wall_total_s": f"{build_s + test_s:.3f}",
            "target_bytes": measured["target_bytes"],
            "target_apparent_bytes": measured["target_apparent_bytes"],
            "build_dir_bytes": measured["build_dir_bytes"],
            "deps_files": measured["deps_files"],
            "deps_executables": measured["deps_executables"],
            "deps_bytes": measured["deps_bytes"],
            "unit_dirs": measured["unit_dirs"],
            "unit_files": measured["unit_files"],
            "unit_executables": measured["unit_executables"],
            "unit_bytes": measured["unit_bytes"],
            "incremental_bytes": measured["incremental_bytes"],
            "experiment_total_bytes": usage["total"],
            "registry_delta_bytes": usage["registry_delta"],
            "sccache_bytes": usage["sccache"],
            "free_bytes": usage["free"],
            "notes": notes[:300],
        }
        append_result(row)
        log(
            f"{variant.name} iter {i} after_test "
            f"target={measured['target_bytes']} unit_dirs={measured['unit_dirs']} "
            f"unit_files={measured['unit_files']} unit_execs={measured['unit_executables']} "
            f"deps_files={measured['deps_files']} build={build_s:.2f}s test={test_s:.2f}s"
        )

        mit = apply_mitigation(variant, env, fixture, target_dir, first=False, swarfr=swarfr)
        if mit:
            measured2 = measure_dirs(target_dir, build_dir if variant.kind == "nightly" else None)
            usage2 = experiment_usage(sccache_dir if variant.kind == "sccache" else None)
            update_peak(usage2["total"])
            row2 = dict(row)
            row2.update(
                {
                    "phase": "after_mitigation",
                    "target_bytes": measured2["target_bytes"],
                    "target_apparent_bytes": measured2["target_apparent_bytes"],
                    "build_dir_bytes": measured2["build_dir_bytes"],
                    "deps_files": measured2["deps_files"],
                    "deps_executables": measured2["deps_executables"],
                    "deps_bytes": measured2["deps_bytes"],
                    "unit_dirs": measured2["unit_dirs"],
                    "unit_files": measured2["unit_files"],
                    "unit_executables": measured2["unit_executables"],
                    "unit_bytes": measured2["unit_bytes"],
                    "incremental_bytes": measured2["incremental_bytes"],
                    "experiment_total_bytes": usage2["total"],
                    "registry_delta_bytes": usage2["registry_delta"],
                    "sccache_bytes": usage2["sccache"],
                    "free_bytes": usage2["free"],
                    "notes": mit[:300],
                }
            )
            append_result(row2)
            log(
                f"{variant.name} iter {i} after_mitigation "
                f"target={measured2['target_bytes']} unit_dirs={measured2['unit_dirs']} "
                f"unit_files={measured2['unit_files']} unit_execs={measured2['unit_executables']} "
                f"{mit[:200]}"
            )
            usage = usage2
        growth = usage["total"] - prev_total
        if growth > max_growth:
            max_growth = growth
        prev_total = usage["total"]
        last_growth = max(last_growth, max_growth)
    return max(max_growth, last_growth)


def handle_signal(signum: int, _frame: Any) -> None:
    global stop_requested
    stop_requested = True
    log(f"signal {signum} received; will stop at next cap check")


def main_wrapper() -> int:
    """Append-only run of WRAPPER_VARIANTS: keeps results.csv, meta.json and the first peak."""
    global registry_baseline, peak_experiment_bytes
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    meta = json.loads((RESULTS_DIR / "meta.json").read_text(encoding="utf-8"))
    registry_baseline = int(meta["registry_baseline_bytes"])
    peak_experiment_bytes = 0
    if not SLIM_BIN.is_file():
        raise SystemExit(f"missing wrapper binary {SLIM_BIN}; build cargo-target-slim/rustc-slim first")
    usage = experiment_usage()
    update_peak(usage["total"])
    cap_log("check", usage, estimate=0, projected=usage["total"], action="wrapper bench start", variant="", iteration=None)
    last_growth = 100 * 1024 * 1024
    swarfr: Path | None = None
    only = None
    if "--only" in sys.argv:
        only = set(sys.argv[sys.argv.index("--only") + 1].split(","))
    for variant in WRAPPER_VARIANTS:
        if only is not None and variant.name not in only:
            continue
        if variant.kind == "swarfr":
            swarfr = build_swarfr(estimate=last_growth)
        last_growth = run_variant(variant, last_growth=last_growth, swarfr=swarfr)
    usage = experiment_usage()
    update_peak(usage["total"])
    cap_log("check", usage, estimate=0, projected=usage["total"], action="wrapper bench finished", variant="", iteration=None)
    summary = {
        "phase": "wrapper forward-edit",
        "peak_experiment_bytes": peak_experiment_bytes,
        "final_usage": usage,
        "enforcement_events": enforcement_events,
        "finished": tz_now(),
        "cap_bytes": CAP_BYTES,
    }
    (RESULTS_DIR / "peak-wrapper-forward.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 0


def main() -> int:
    global registry_baseline
    if "wrapper" in sys.argv[1:]:
        return main_wrapper()
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    EXP_ROOT.mkdir(parents=True, exist_ok=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / "results.csv").unlink(missing_ok=True)
    (EXP_ROOT / "results.csv").unlink(missing_ok=True)
    registry_baseline = du_bytes(HOME / ".cargo" / "registry")
    meta = {
        "started": tz_now(),
        "cap_bytes": CAP_BYTES,
        "cap_definition": "50_000_000_000 bytes (50 GB SI)",
        "min_free_bytes": MIN_FREE_BYTES,
        "iterations": ITERATIONS,
        "stable_toolchain": STABLE_TOOLCHAIN,
        "nightly_toolchain": NIGHTLY_TOOLCHAIN,
        "registry_baseline_bytes": registry_baseline,
        "exp_root": str(EXP_ROOT),
        "rustc": subprocess.run(
            [str(HOME / ".cargo/bin/rustc"), f"+{STABLE_TOOLCHAIN}", "--version"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip(),
        "cargo": subprocess.run(
            cargo_cmd(STABLE_TOOLCHAIN, "--version"),
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip(),
    }
    (RESULTS_DIR / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    (EXP_ROOT / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    log(f"start meta={meta}")
    usage = experiment_usage()
    update_peak(usage["total"])
    cap_log("check", usage, estimate=0, projected=usage["total"], action="baseline at start", variant="", iteration=None)

    swarfr: Path | None = None
    last_growth = 0
    # Conservative first estimate: 500 MiB per variant if we have no data yet.
    last_growth = 500 * 1024 * 1024
    for variant in VARIANTS:
        if variant.kind == "swarfr":
            swarfr = build_swarfr(estimate=last_growth)
        try:
            last_growth = run_variant(variant, last_growth=last_growth, swarfr=swarfr)
        except SystemExit as exc:
            log(f"stopped during {variant.name}: {exc}")
            (RESULTS_DIR / "peak.json").write_text(
                json.dumps(
                    {
                        "peak_experiment_bytes": peak_experiment_bytes,
                        "enforcement_events": enforcement_events,
                        "stopped": str(exc),
                        "finished": tz_now(),
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            raise
    usage = experiment_usage()
    update_peak(usage["total"])
    cap_log("check", usage, estimate=0, projected=usage["total"], action="all variants finished", variant="", iteration=None)
    summary = {
        "peak_experiment_bytes": peak_experiment_bytes,
        "final_usage": usage,
        "enforcement_events": enforcement_events,
        "finished": tz_now(),
        "cap_bytes": CAP_BYTES,
        "registry_baseline_bytes": registry_baseline,
    }
    (RESULTS_DIR / "peak.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (EXP_ROOT / "peak.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    log(f"done peak={peak_experiment_bytes} final={usage}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
