# cargo-target-slim

A small measurement harness for a recurring Cargo pain: each `cargo test`
run leaves one-off test binaries under `target/debug/deps` that are not
reused, so `target/` grows across edit/test cycles.

This directory lives in [pyrlyn/tools](https://github.com/pyrlyn/tools)
because that repository already hosts shared Cargo cache helpers
(`ptools cache`, `ptools sweep`, `ptools swarfr`). Local notes that started
this work are at `~/GitHub/listepo/research/cargo-target-slim` (that tree
is not tracked in `listepo/workspace`).

The harness does **not** change any other repository. All experiment
artifacts are written under `~/Grok/cargo-target-slim-exp` (never `/tmp`).

## What it measures

A three-crate fixture workspace (`core`, `util`, `app`) with unit tests,
integration tests, and two modest crates.io dependencies (`anyhow`,
`serde`). The script runs `cargo build --workspace` and
`cargo test --workspace` for 20 iterations, editing library code and a
test between iterations so new test binary hashes appear.

On Cargo 1.100 the intermediate layout changed: there is no
`target/debug/deps`. Test binaries and crate artifacts live under
`target/debug/build/<package>/<hash>/out/` (build-dir layout v2). The
CSV still records `deps_*` for a leftover v1 `deps/` directory (zero on
1.100) and adds `unit_*` for the v2 `build/` tree, which is where stale
test units actually accumulate.

After every run it records:

- on-disk and apparent size of `target/`
- file count and executable count in `debug/deps`
- size of `incremental/`
- wall time of `cargo build` and `cargo test`
- a 50 GB SI hard cap over experiment artifacts (see below)

Then it repeats the loop with one mitigation at a time:

| Variant | What changes |
| --- | --- |
| `baseline` | default stable Cargo 1.100 profiles |
| `sweep_stamp` | `cargo sweep --stamp` / `--file` between runs |
| `fingerprint_gc` | delete `debug/deps` artifacts not listed in `cargo test --message-format=json` |
| `clean_p` | `cargo clean -p core -p util -p app` between runs |
| `incremental_false` | `CARGO_INCREMENTAL=0` / `[profile.dev] incremental = false` |
| `line_tables` | `debug = "line-tables-only"`, `split-debuginfo = "unpacked"`, deps `debug = 0` |
| `sccache` | `RUSTC_WRAPPER=sccache` with its cache under the experiment root |
| `nightly_builddir_gc` | nightly, `CARGO_BUILD_BUILD_DIR` split, `cargo clean -Zgc gc` after each run |
| `swarfr` | lossless `swarfr run` on the variant target dir after each run |

## Disk caps

- **50 GB SI** (`50_000_000_000` bytes) for this job: experiment target
  dirs, the experiment sccache dir, growth of `~/.cargo/registry` versus
  a baseline taken at start, and a RAM disk if one were used (this
  harness does not create one).
- Before each variant loop and each iteration the script adds the
  previous run's growth times the remaining iterations. If that projection
  would cross 50 GB, it deletes this job's own artifacts first (completed
  variant targets, sccache, the swarfr build dir), logs the event, and
  continues. If it is still over the cap, it stops.
- It also stops if the Mac has less than **20 GiB** free.

Every cap check is appended to `results/cap-log.jsonl`. Peak usage and
enforcement events are in `results/peak.json`. Size-over-time numbers
are in `results/results.csv`. A written summary is in
[results/REPORT.md](results/REPORT.md).

## How to rerun

On Ivan's Mac, with Homebrew and rustup on `PATH`:

```sh
export PATH="/opt/homebrew/bin:$PATH"
python3 cargo-target-slim/scripts/run_bench.py
```

The script uses the `1.100.0` toolchain for stable variants and
`nightly-2026-11-24` for the nightly variant. It expects
`cargo-sweep` 0.8.0 and `sccache` 0.18.0 where mise installed them, and
will try to build `swarfr` from `~/GitHub/listepo/apps/swarfr` into the
experiment root if no binary is on disk.


## Toggle-edit and Cranelift follow-up

`scripts/run_toggle_bench.py` runs 20 cycles of “edit one test, `cargo test`, revert, `cargo test`”
on a crate with 81 tests in a single binary, once per mitigation, including nightly LLVM vs
Cranelift (`rustc-codegen-cranelift-preview`). It appends [results/toggle-results.csv](results/toggle-results.csv)
and does not wipe the first `results.csv`. See [results/REPORT.md](results/REPORT.md).


## Round 2 additions

- `rustc-slim/`: std-only `rustc` wrapper prototype (stale-object cleaning, optional content-hash reuse), with its own README (risks, Cargo patch points).
- `cargo-slim-d/slim-d.patch`: patch against Cargo `rust-1.100.0` (`3acc79c`) that restores a unit's earlier outputs by content hash instead of recompiling after a revert. Build it yourself into a private directory and call the binary by path; never replace the system cargo.
- `scripts/run_d_bench.py`: toggle scenario with a counting wrapper, fingerprint logs and before/after snapshot diffs.
- `scripts/run_large_bench.py`: full build + tests of a cloned project (tokio/ripgrep) under several settings, with in-flight cap enforcement.
- Results and analysis: `results/REPORT.md` (section 7 labels every approach known or novel).

## Round 3: bounded generation store, B/C scaffolding

- `scripts/run_d_cap_bench.py`, `scripts/summarize_d_cap.py`, `results/d-cap-results.csv`: D with a bounded LRU store, target + store counted together (REPORT.md section 4b).
- `rustc-slim-driver/` (approach B) and `test-host/` (approach C): **compiled and smoke-tested only, not benchmarked.** The driver replaces `OutputFilenames` in `after_expansion` with a copy that has no `invocation_temp`; the host `dlopen()`s a test dylib built with `-C link-arg=-dynamiclib`. `scripts/run_bsc_bench.py` is the (never completed) harness for B, C and the D combinations.
