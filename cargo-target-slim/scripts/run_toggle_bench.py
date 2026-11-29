#!/usr/bin/env python3
"""Toggle-edit and Cranelift-vs-LLVM measurements. Appends; does not wipe the first run."""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Mapping

import run_bench as rb

NIGHTLY = rb.NIGHTLY_TOOLCHAIN
CYCLES = 20
CRATE = "manytests"
TOGGLE_A = 'let marker = "TOGGLE_A";'
TOGGLE_B = 'let marker = "TOGGLE_B";'

TOGGLE_CSV_FIELDS = [
    "variant",
    "cycle",
    "step",
    "wall_test_s",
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
    "test_binary_bytes",
    "compiling_units",
    "fresh_units",
    "backend",
    "experiment_total_bytes",
    "registry_delta_bytes",
    "sccache_bytes",
    "free_bytes",
    "notes",
]


def log(msg: str) -> None:
    rb.log(msg)


def write_manytests(dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    (dest / "Cargo.toml").write_text(
        f"""[package]
name = "{CRATE}"
version = "0.1.0"
edition = "2021"
""",
        encoding="utf-8",
    )
    src = dest / "src"
    src.mkdir()
    tests = []
    for i in range(80):
        tests.append(
            f"""
    #[test]
    fn case_{i:02d}() {{
        assert_eq!(add({i}, 1), {i + 1});
        assert_eq!(token().len(), 4);
    }}
"""
        )
    (src / "lib.rs").write_text(
        """pub fn token() -> &'static str {
    "base"
}

pub fn add(a: u32, b: u32) -> u32 {
    a.wrapping_add(b)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn toggle() {
        let marker = "TOGGLE_A";
        assert!(!marker.is_empty());
        assert_eq!(token(), "base");
    }
"""
        + "".join(tests)
        + "}\n",
        encoding="utf-8",
    )


def set_toggle(fixture: Path, edited: bool) -> None:
    lib = fixture / "src" / "lib.rs"
    text = lib.read_text(encoding="utf-8")
    if edited:
        if TOGGLE_A not in text:
            raise RuntimeError("TOGGLE_A missing; fixture not in expected state")
        text = text.replace(TOGGLE_A, TOGGLE_B)
    else:
        if TOGGLE_B in text:
            text = text.replace(TOGGLE_B, TOGGLE_A)
        elif TOGGLE_A not in text:
            raise RuntimeError("neither toggle marker present")
    lib.write_text(text, encoding="utf-8")


def write_config(fixture: Path, body: str) -> None:
    cargo_dir = fixture / ".cargo"
    if not body.strip():
        cfg = cargo_dir / "config.toml"
        if cfg.exists():
            cfg.unlink()
        return
    cargo_dir.mkdir(exist_ok=True)
    (cargo_dir / "config.toml").write_text(body.lstrip() + "\n", encoding="utf-8")


CONFIGS = {
    "cranelift": """
[unstable]
codegen-backend = true

[profile.dev]
codegen-backend = "cranelift"
""",
    "checksum": """
[unstable]
checksum-freshness = true

[build]
fingerprint = "content"
""",
    "cranelift_checksum": """
[unstable]
codegen-backend = true
checksum-freshness = true

[profile.dev]
codegen-backend = "cranelift"

[build]
fingerprint = "content"
""",
    "incremental_false": """
[profile.dev]
incremental = false
""",
}


def count_compile_lines(output: str) -> tuple[int, int]:
    compiling = len(re.findall(r"^\s*Compiling\s+", output, flags=re.M))
    fresh = len(re.findall(r"^\s*Fresh\s+", output, flags=re.M))
    return compiling, fresh


def largest_test_binary(target_dir: Path, build_dir: Path | None) -> int:
    """Apparent size of the largest manytests test executable under the target/build dirs."""
    best = 0
    roots = [target_dir]
    if build_dir is not None:
        roots.append(build_dir)
    for root in roots:
        if not root.exists():
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                p = Path(dirpath) / name
                try:
                    st = p.stat()
                except OSError:
                    continue
                if not (st.st_mode & 0o111):
                    continue
                if CRATE in name or name.startswith("manytests") or "libmanytests" in name:
                    if st.st_size > best:
                        best = st.st_size
                # layout v2 test bin: manytests-<hash> in out/
                if p.parent.name == "out" and CRATE in name and st.st_size > best:
                    best = st.st_size
    return best


def prune_older_units(target_dir: Path) -> str:
    """Keep only the newest unit dir per (package, artifact stem)."""
    build = target_dir / "debug" / "build"
    if not build.is_dir():
        return "no build dir"
    removed = 0
    freed = 0
    # Group unit dirs by package + primary artifact stem (strip trailing -hash).
    groups: dict[tuple[str, str], list[Path]] = {}
    hash_re = re.compile(r"^(?P<stem>.+)-[0-9a-f]{8,16}$")
    for pkg in build.iterdir():
        if not pkg.is_dir():
            continue
        for unit in pkg.iterdir():
            if not unit.is_dir():
                continue
            out = unit / "out"
            stems: set[str] = set()
            if out.is_dir():
                for art in out.iterdir():
                    if not art.is_file():
                        continue
                    m = hash_re.match(art.name)
                    stems.add(m.group("stem") if m else art.name)
            key_stem = next(iter(stems)) if len(stems) == 1 else unit.name
            groups.setdefault((pkg.name, key_stem), []).append(unit)
    for _key, units in groups.items():
        if len(units) <= 1:
            continue
        units_sorted = sorted(units, key=lambda p: p.stat().st_mtime, reverse=True)
        for old in units_sorted[1:]:
            try:
                sz = rb.du_bytes(old)
                shutil.rmtree(old)
                removed += 1
                freed += sz
            except OSError as exc:
                log(f"prune skip {old}: {exc}")
    return f"removed_units={removed} on_disk_freed={freed}"


def cargo_test_measured(
    env: Mapping[str, str],
    fixture: Path,
    toolchain: str,
) -> tuple[float, int, str, int, int]:
    t0 = time.perf_counter()
    proc = rb.subprocess.run(
        rb.cargo_cmd(toolchain, "test", "--offline"),
        cwd=fixture,
        env=dict(env),
        text=True,
        capture_output=True,
        check=False,
    )
    elapsed = time.perf_counter() - t0
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    compiling, fresh = count_compile_lines(out)
    if proc.returncode != 0:
        log(f"cargo test failed rc={proc.returncode}\n{out[-3000:]}")
    # First run may need network if lock not ready; retry without --offline once.
    if proc.returncode != 0 and "offline" in out.lower():
        t0 = time.perf_counter()
        proc = rb.subprocess.run(
            rb.cargo_cmd(toolchain, "test"),
            cwd=fixture,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
        )
        elapsed = time.perf_counter() - t0
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        compiling, fresh = count_compile_lines(out)
        if proc.returncode != 0:
            log(f"cargo test retry failed rc={proc.returncode}\n{out[-3000:]}")
    passed = sum(int(m) for m in re.findall(r"(\d+) passed", out))
    failed = sum(int(m) for m in re.findall(r"(\d+) failed", out))
    note = f"rc={proc.returncode} passed={passed} failed={failed}"
    tail = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if tail:
        note += " " + tail[-1][:180]
    return elapsed, proc.returncode, note, compiling, fresh


def cap_check(variant: str, cycle: int | None, estimate: int, keep: list[Path], stage: str) -> dict[str, int]:
    usage = rb.experiment_usage()
    rb.update_peak(usage["total"])
    projected = usage["total"] + max(0, estimate)
    action = "ok"
    if usage["free"] < rb.MIN_FREE_BYTES:
        action = "free disk below 20 GiB; cleaning only caches and this job's artifacts"
        rb.cap_log(
            "enforce",
            usage,
            estimate=estimate,
            projected=projected,
            action=action,
            variant=variant,
            iteration=cycle,
        )
        rb.clean_job_artifacts(keep_targets=keep, reason=action)
        # Also try a nightly global-cache gc; never touch other project target dirs.
        rb.subprocess.run(
            rb.cargo_cmd(NIGHTLY, "clean", "gc", "-Zgc"),
            env=rb.base_env(NIGHTLY),
            text=True,
            capture_output=True,
            check=False,
        )
        usage = rb.experiment_usage()
        rb.update_peak(usage["total"])
        projected = usage["total"] + max(0, estimate)
        if usage["free"] < rb.MIN_FREE_BYTES:
            action = "stop: still below 20 GiB free after cleaning caches and job artifacts"
            rb.cap_log("stop", usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=cycle)
            raise SystemExit(action)
        rb.cap_log("check", usage, estimate=estimate, projected=projected, action="continuing after 20 GiB cleanup", variant=variant, iteration=cycle)
        return usage
    if projected > rb.CAP_BYTES or usage["total"] > rb.CAP_BYTES:
        action = f"projected over 50 GB cap at {stage}; cleaning this job's own artifacts"
        rb.cap_log("enforce", usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=cycle)
        rb.clean_job_artifacts(keep_targets=keep, reason=action)
        usage = rb.experiment_usage()
        rb.update_peak(usage["total"])
        projected = usage["total"] + max(0, estimate)
        if usage["total"] > rb.CAP_BYTES or projected > rb.CAP_BYTES:
            action = "stop: still over 50 GB cap after cleaning job artifacts"
            rb.cap_log("stop", usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=cycle)
            raise SystemExit(action)
        rb.cap_log("check", usage, estimate=estimate, projected=projected, action="continuing after 50 GB cleanup", variant=variant, iteration=cycle)
        return usage
    rb.cap_log("check", usage, estimate=estimate, projected=projected, action=action, variant=variant, iteration=cycle)
    return usage


def append_toggle(row: dict[str, Any]) -> None:
    rb.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    for dest in (rb.RESULTS_DIR / "toggle-results.csv", rb.EXP_ROOT / "toggle-results.csv"):
        new = not dest.exists()
        with dest.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=TOGGLE_CSV_FIELDS)
            if new:
                writer.writeheader()
            writer.writerow({k: row.get(k, "") for k in TOGGLE_CSV_FIELDS})


def backend_of(kind: str) -> str:
    if "cranelift" in kind:
        return "cranelift"
    if kind in {"llvm", "checksum", "gc", "baseline_nightly"}:
        return "llvm-nightly"
    return "llvm-stable"


def make_env(kind: str, target_dir: Path, build_dir: Path, sccache_dir: Path) -> dict[str, str]:
    nightly_kinds = {
        "llvm",
        "cranelift",
        "checksum",
        "gc",
        "cranelift_sccache",
        "baseline_nightly",
        "cranelift_checksum",
    }
    toolchain = NIGHTLY if kind in nightly_kinds else rb.STABLE_TOOLCHAIN
    env = rb.base_env(toolchain)
    env["CARGO_TARGET_DIR"] = str(target_dir)
    if kind == "separate_target":
        # Tests go to a dedicated dir; nothing else is used in this variant.
        env["CARGO_TARGET_DIR"] = str(target_dir)
    if kind in {"sccache", "cranelift_sccache"}:
        env["RUSTC_WRAPPER"] = str(rb.SCCACHE)
        env["SCCACHE_DIR"] = str(sccache_dir)
        env["SCCACHE_CACHE_SIZE"] = "10G"
    if kind == "incremental_false":
        env["CARGO_INCREMENTAL"] = "0"
    rb.apply_wrapper_env(kind, f"toggle_{kind}", env)
    return env


WRAPPER_VARIANTS: list[tuple[str, str]] = [
    ("togglew_baseline", "separate_target"),
    ("togglew_incremental_false", "incremental_false"),
    ("togglew_clean_p", "clean_p"),
    ("togglew_wrap_clean", "wrap_clean"),
    ("togglew_wrap_reuse", "wrap_reuse"),
]

VARIANTS: list[tuple[str, str]] = [
    # name, kind
    ("toggle_llvm", "llvm"),
    ("toggle_cranelift", "cranelift"),
    ("toggle_checksum_freshness", "checksum"),
    ("toggle_incremental_false", "incremental_false"),
    ("toggle_separate_target_dir", "separate_target"),
    ("toggle_clean_p", "clean_p"),
    ("toggle_prune_newest", "prune_newest"),
    ("toggle_sweep", "sweep"),
    ("toggle_gc", "gc"),
    ("toggle_sccache", "sccache"),
    ("toggle_cranelift_sccache", "cranelift_sccache"),
]


def apply_step_mitigation(kind: str, env: Mapping[str, str], fixture: Path, target_dir: Path, toolchain: str) -> str:
    if kind == "clean_p":
        proc = rb.subprocess.run(
            rb.cargo_cmd(toolchain, "clean", "-p", CRATE),
            cwd=fixture,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
        )
        return f"clean_p rc={proc.returncode} {(proc.stdout or '') + (proc.stderr or '')}".strip()[:240]
    if kind == "prune_newest":
        return prune_older_units(target_dir)
    if kind == "sweep":
        if not rb.CARGO_SWEEP.is_file():
            return "cargo-sweep missing"
        proc = rb.subprocess.run(
            [str(rb.CARGO_SWEEP), "sweep", "--file"],
            cwd=fixture,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
        )
        rb.subprocess.run(
            [str(rb.CARGO_SWEEP), "sweep", "--stamp"],
            cwd=fixture,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
        )
        return f"sweep {(proc.stdout or '') + (proc.stderr or '')}".strip()[:240]
    if kind == "gc":
        proc = rb.subprocess.run(
            rb.cargo_cmd(NIGHTLY, "clean", "gc", "-Zgc"),
            cwd=fixture,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
        )
        return f"gc rc={proc.returncode} {(proc.stdout or '') + (proc.stderr or '')}".strip()[:240]
    return ""


def record(
    *,
    variant: str,
    kind: str,
    cycle: int,
    step: str,
    elapsed: float,
    rc_note: str,
    compiling: int,
    fresh: int,
    target_dir: Path,
    build_dir: Path | None,
    sccache_dir: Path,
) -> dict[str, int]:
    measured = rb.measure_dirs(target_dir, build_dir)
    usage = rb.experiment_usage(sccache_dir if "sccache" in kind else None)
    rb.update_peak(usage["total"])
    row = {
        "variant": variant,
        "cycle": cycle,
        "step": step,
        "wall_test_s": f"{elapsed:.3f}",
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
        "test_binary_bytes": largest_test_binary(target_dir, build_dir),
        "compiling_units": compiling,
        "fresh_units": fresh,
        "backend": backend_of(kind),
        "experiment_total_bytes": usage["total"],
        "registry_delta_bytes": usage["registry_delta"],
        "sccache_bytes": usage["sccache"],
        "free_bytes": usage["free"],
        "notes": rc_note[:300],
    }
    append_toggle(row)
    log(
        f"{variant} cycle {cycle} {step} target={measured['target_bytes']} "
        f"incr={measured['incremental_bytes']} units={measured['unit_dirs']} "
        f"files={measured['unit_files']} bin={row['test_binary_bytes']} "
        f"compiling={compiling} fresh={fresh} time={elapsed:.2f}s"
    )
    return usage


def run_variant(name: str, kind: str, last_growth: int) -> int:
    fixture = rb.EXP_ROOT / "fixtures" / name
    target_dir = rb.EXP_ROOT / "targets" / name
    build_dir = rb.EXP_ROOT / "build-dirs" / name
    sccache_dir = rb.EXP_ROOT / "sccache"
    write_manytests(fixture)
    cfg_key = kind if kind in CONFIGS else ""
    if kind == "cranelift_sccache":
        cfg_key = "cranelift"
    write_config(fixture, CONFIGS.get(cfg_key, ""))
    set_toggle(fixture, edited=False)
    nightly_kinds = {
        "llvm",
        "cranelift",
        "checksum",
        "gc",
        "cranelift_sccache",
        "baseline_nightly",
        "cranelift_checksum",
    }
    toolchain = NIGHTLY if kind in nightly_kinds else rb.STABLE_TOOLCHAIN
    env = make_env(kind, target_dir, build_dir, sccache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    keep = [target_dir, fixture]
    cap_check(name, 0, max(last_growth, 0) * CYCLES * 2, keep, f"before {name}")
    # online lockfile once
    rb.subprocess.run(
        rb.cargo_cmd(toolchain, "generate-lockfile"),
        cwd=fixture,
        env=dict(env),
        text=True,
        capture_output=True,
        check=False,
    )
    if kind == "sweep":
        rb.subprocess.run(
            [str(rb.CARGO_SWEEP), "sweep", "--stamp"],
            cwd=fixture,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
        )

    prev = rb.experiment_usage()["total"]
    max_growth = 0
    for cycle in range(1, CYCLES + 1):
        remaining = (CYCLES - cycle + 1) * 2
        estimate = max(last_growth, max_growth, 2 * 1024 * 1024) * remaining
        cap_check(name, cycle, estimate, keep, f"before {name} cycle {cycle}")

        set_toggle(fixture, edited=True)
        elapsed, _rc, note, compiling, fresh = cargo_test_measured(env, fixture, toolchain)
        usage = record(
            variant=name,
            kind=kind,
            cycle=cycle,
            step="after_edit",
            elapsed=elapsed,
            rc_note=note,
            compiling=compiling,
            fresh=fresh,
            target_dir=target_dir,
            build_dir=None,
            sccache_dir=sccache_dir,
        )
        mit = apply_step_mitigation(kind, env, fixture, target_dir, toolchain)
        if mit:
            log(f"{name} cycle {cycle} after_edit mitigation: {mit}")
            record(
                variant=name,
                kind=kind,
                cycle=cycle,
                step="after_edit_mitigation",
                elapsed=0.0,
                rc_note=mit,
                compiling=0,
                fresh=0,
                target_dir=target_dir,
                build_dir=None,
                sccache_dir=sccache_dir,
            )

        set_toggle(fixture, edited=False)
        elapsed, _rc, note, compiling, fresh = cargo_test_measured(env, fixture, toolchain)
        usage = record(
            variant=name,
            kind=kind,
            cycle=cycle,
            step="after_revert",
            elapsed=elapsed,
            rc_note=note,
            compiling=compiling,
            fresh=fresh,
            target_dir=target_dir,
            build_dir=None,
            sccache_dir=sccache_dir,
        )
        mit = apply_step_mitigation(kind, env, fixture, target_dir, toolchain)
        if mit:
            log(f"{name} cycle {cycle} after_revert mitigation: {mit}")
            record(
                variant=name,
                kind=kind,
                cycle=cycle,
                step="after_revert_mitigation",
                elapsed=0.0,
                rc_note=mit,
                compiling=0,
                fresh=0,
                target_dir=target_dir,
                build_dir=None,
                sccache_dir=sccache_dir,
            )
        growth = usage["total"] - prev
        if growth > max_growth:
            max_growth = growth
        prev = usage["total"]
        last_growth = max(last_growth, max_growth)
    return max(max_growth, last_growth)


def smoke_cranelift() -> None:
    fixture = rb.EXP_ROOT / "fixtures" / "cranelift-smoke"
    target = rb.EXP_ROOT / "targets" / "cranelift-smoke"
    write_manytests(fixture)
    write_config(fixture, CONFIGS["cranelift"])
    env = make_env("cranelift", target, target, rb.EXP_ROOT / "sccache")
    target.mkdir(parents=True, exist_ok=True)
    elapsed, rc, note, compiling, fresh = cargo_test_measured(env, fixture, NIGHTLY)
    log(f"cranelift smoke rc={rc} time={elapsed:.2f}s compiling={compiling} fresh={fresh} {note}")
    if rc != 0:
        raise SystemExit(f"cranelift smoke failed: {note}")


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    rb.EXP_ROOT.mkdir(parents=True, exist_ok=True)
    rb.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = rb.RESULTS_DIR / "meta.json"
    peak_path = rb.RESULTS_DIR / "peak.json"
    orig_baseline = None
    if meta_path.exists():
        orig = json.loads(meta_path.read_text(encoding="utf-8"))
        orig_baseline = orig.get("registry_baseline_bytes")
    rb.registry_baseline = int(orig_baseline or rb.du_bytes(rb.HOME / ".cargo" / "registry"))
    if peak_path.exists():
        peak = json.loads(peak_path.read_text(encoding="utf-8"))
        rb.peak_experiment_bytes = int(peak.get("peak_experiment_bytes") or 0)
    log(
        f"toggle+cranelift start registry_baseline={rb.registry_baseline} "
        f"peak_so_far={rb.peak_experiment_bytes} cap={rb.CAP_BYTES}"
    )
    usage = rb.experiment_usage()
    rb.update_peak(usage["total"])
    rb.cap_log("check", usage, estimate=0, projected=usage["total"], action="toggle bench start", variant="", iteration=None)

    wrapper_mode = "wrapper" in sys.argv[1:]
    if not wrapper_mode:
        smoke_cranelift()

    last_growth = 8 * 1024 * 1024
    for name, kind in WRAPPER_VARIANTS if wrapper_mode else VARIANTS:
        try:
            last_growth = run_variant(name, kind, last_growth)
        except SystemExit as exc:
            log(f"stopped during {name}: {exc}")
            write_peak(str(exc))
            raise
    usage = rb.experiment_usage()
    rb.update_peak(usage["total"])
    rb.cap_log("check", usage, estimate=0, projected=usage["total"], action="toggle bench finished", variant="", iteration=None)
    write_peak(None, "wrapper toggle" if wrapper_mode else "toggle+cranelift")
    log(f"toggle+cranelift done peak={rb.peak_experiment_bytes} final={usage}")
    return 0


def write_peak(stopped: str | None, phase: str = "toggle+cranelift") -> None:
    usage = rb.experiment_usage()
    summary = {
        "peak_experiment_bytes": rb.peak_experiment_bytes,
        "final_usage": usage,
        "enforcement_events": rb.enforcement_events,
        "finished": rb.tz_now(),
        "cap_bytes": rb.CAP_BYTES,
        "registry_baseline_bytes": rb.registry_baseline,
        "stopped": stopped,
        "phase": phase,
    }
    toggle_name = "peak-wrapper-toggle.json" if phase.startswith("wrapper") else "peak-toggle.json"
    for dest in (rb.RESULTS_DIR / toggle_name, rb.EXP_ROOT / toggle_name):
        # Do not overwrite the first-run peak.json with a smaller number; write peak-toggle
        # and only update peak.json if this peak is higher or dest is peak-toggle.
        if dest.name == "peak.json" and dest.exists():
            old = json.loads(dest.read_text(encoding="utf-8"))
            old_peak = int(old.get("peak_experiment_bytes") or 0)
            if rb.peak_experiment_bytes < old_peak:
                old["toggle_followup"] = summary
                dest.write_text(json.dumps(old, indent=2) + "\n", encoding="utf-8")
                continue
        dest.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
