---
title: Cargo target growth measurements
tags:
  - tools
  - research
---

# Cargo `target/` growth measurements

Measured on Ivan's Mac (Apple Silicon, APFS) on 28–29 November 2026, Europe/Kiev (UTC+2).
Toolchains: **rustc 1.100.0** (`0ef1bc386`, 2026-11-09) / **cargo 1.100.0** (`3acc79c0c`, 2026-11-05), and **rustc 1.102.0-nightly** (`20fe935d5`, 2026-11-23) with `rustc-codegen-cranelift-preview` installed for that nightly.

The harness is `scripts/run_bench.py` (forward-edit loops) and `scripts/run_toggle_bench.py` (edit a test, `cargo test`, revert, `cargo test`). Raw data: [results.csv](results.csv), [toggle-results.csv](toggle-results.csv), [d-results.csv](d-results.csv), [d-workspace-results.csv](d-workspace-results.csv), [d-diffs.jsonl](d-diffs.jsonl), [large-results.csv](large-results.csv), [cap-log.jsonl](cap-log.jsonl), the `peak*.json` files. D harness: `scripts/run_d_bench.py`; large-project harness: `scripts/run_large_bench.py`; wrapper: `rustc-slim/`; Cargo patch: `cargo-slim-d/slim-d.patch`. Experiment artifacts lived under `~/Grok/cargo-target-slim-exp`, not `/tmp`. No other repositories were modified. No pull request was merged.

## Round 2 summary (28–29 Nov, read this first)

Ivan added a hard constraint in this round: the answer must not rely on known approaches. Everything measured in sections 1–6 below is therefore a **known-approach baseline**; section 7 labels each item. The only new approach that was built and measured is **D** (section 4). A, B, C and E are analysed but not benchmarked (section 9); the combinations are blocked on those.

| What | Result |
| --- | --- |
| **D** (patched cargo, content-addressed generations), 20-cycle toggle | `target/` growth **+155,648 B** vs **+6,221,824 B** stock (−97.5%). **0 rustc runs on all 20 reverts** (stock: 40 rustc runs over 40 steps). Revert re-emits **0 new files** (stock: 67 per step). Tests 81/81 on every step; test names and, for D, the test **binary bytes** after a revert equal the original. Stock binaries differ after a revert. |
| D cost | A generation store next to the target: 2.4 MB for the toggle fixture, 49 MB for the 3-crate workspace (more than the 44 MB target there). |
| Real project (tokio, 1607 tests) | default peak **2.38 GB**; `incremental=false` + `debug=0` (known approach) **674 MB**, tests pass, build 22.1 s → 14.2 s. |
| Stale-`.o`-deleting wrapper | Works (flat, tests pass), but it is cleanup, so it is a known-approach baseline. Upstream Cargo already wipes the unit out dir (`70f2154`, in the `rust-1.101.0` branch, not in 1.100). |
| E (single dep-info file) | `.d` files are **0.03–0.37%** of `target/`, `.o` files **43–83%**. Not worth building. |

## Disk cap

| Rule | Value | What happened |
| --- | --- | --- |
| Hard cap | **50 GB SI** (`50_000_000_000` bytes), covering experiment target dirs, the experiment sccache dir, `~/.cargo/registry` growth vs the start baseline, and a RAM disk if one had been used (none was) | Never approached |
| Free-disk floor | Below **20 GiB** free, clean only caches and this job's artifacts, never other project `target/` dirs | Free space stayed above **70 GiB**; no cleanup was required |
| Cap checks | 1013 lines in `cap-log.jsonl` (before each variant and each iteration/cycle, plus in-flight sampling of the large builds every 8 s) | **0 enforcement events**, **0 stops** |
| Peak actually reached | **24,505,020,416 bytes (24.5 GB, 49% of the cap)** at 2026-11-29 01:17:44 +02, dominated by the ten kept tokio target dirs (about 18 GB). Rounds 1 and 2 before the tokio runs peaked at 667,987,968 (first run) and 1,075,367,936 (wrapper runs) bytes | Free disk never below 70.8 GiB (lowest sampled 76.0 GB) |

## Layout note (Cargo 1.100)

On 1.100, intermediate artifacts use **build-dir layout v2**. There is no `target/debug/deps`. Test binaries and crate outputs live under `target/debug/build/<package>/<hash>/out/`. The CSV `deps_*` columns are zero on this toolchain. `unit_*` counts the v2 `debug/build/` tree. That is where growth actually happened.

## 1. Forward-edit workspace (20 iterations)

Fixture: a three-crate workspace (`core`, `util`, `app`) with unit tests, one integration-test binary, and crates.io deps `anyhow` and `serde`. Each iteration changed a library constant and a test comment, then ran `cargo build --workspace` and `cargo test --workspace`. That is a *forward* edit: the source never returns to an earlier state.

Sizes below are **after `cargo test`** at iteration 1 vs 20, unless noted. Times for iterations 2–20 (iteration 1 is the cold compile).

| Variant | target/ iter 1 | target/ iter 20 | Delta | unit files | incremental/ | mean build s | mean test s | What happened |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `baseline` | 45,031,424 (42.95 MiB) | 47,464,448 (45.27 MiB) | +2,433,024 | 357 → 3340 | 5,406,720 → 5,427,200 | 0.313 | 1.430 | Grows. 3144 leftover `*.o` files in unit dirs. Test executable count stayed 11. `unit_dirs` stayed 30 (same hashes). |
| `sweep_stamp` | 45,035,520 | 47,468,544 | +2,433,024 | 357 → 3340 | 5,406,720 → 5,427,200 | 0.317 | 1.432 | `cargo sweep --file` reported “Cleaned nothing” every time. No help. |
| `fingerprint_gc` | 45,035,520 | 47,714,304 (45.50 MiB) | +2,678,784 | 357 → 3226 | 5,406,720 → 5,427,200 | 2.661 | 1.467 | After cleanup: 46,964,736 (44.79 MiB), 21 unit dirs, 790,528 bytes freed (9 unused units). Does **not** remove `*.o` piled up *inside* a still-used unit. Extra `cargo test --message-format=json` inflated build time. |
| `clean_p` | 45,031,424 | 45,031,424 | 0 | 357 → 357 | 5,406,720 → 5,406,720 | 0.322 | 1.407 | After each test, `cargo clean -p core -p util -p app` removed 427 files / 13.3 MiB (target then 31,838,208, incremental 0). **Stops growth** of local crate artifacts; next iteration rebuilds them. Deps remain. |
| `incremental_false` | 40,042,496 (38.19 MiB) | 40,288,256 (38.42 MiB) | +245,760 | 209 → 209 | 0 → 0 | 0.314 | 1.287 | **Stops the `*.o` pile-up.** Small leftover growth only. Fastest test time of this group. Incremental rebuild of a single crate is no longer cheaper than a non-incremental one here. |
| `line_tables` | 41,529,344 (39.61 MiB) | 42,639,360 (40.66 MiB) | +1,110,016 | 353 → 3336 | 4,567,040 → 4,587,520 | 0.314 | 1.388 | Smaller starting `target/` (and incremental) than baseline, but **files still climb** (3336) because incremental `*.o` still accumulate. |
| `sccache` | 45,031,424 | 47,464,448 | +2,433,024 | 357 → 3340 | 5,406,720 → 5,427,200 | 0.345 | 1.454 | Same growth as baseline. sccache does not collect stale incremental objects. |
| `nightly_builddir_gc` | 606,208 (0.58 MiB) in *target-dir* | 606,208 | 0 (target-dir) | 358 → 358 | 4,558,848 → 4,583,424 | 0.324 | 1.401 | Intermediates went to a split `CARGO_BUILD_BUILD_DIR`. The final `target-dir` stayed tiny. Unit file count in the build-dir stayed flat. `cargo clean -Zgc gc` **failed** (wrong flag order). Later, `cargo clean gc -Zgc` works and removed 0 target files (it is a *global cache* gc). |
| `swarfr` | 45,031,424 | 47,464,448 | +2,433,024 | 357 → 3340 | 5,406,720 → 5,427,200 | 0.322 | 1.438 | The first hook passed `CARGO_TARGET_DIR` into `swarfr run`. swarfr looks for target dirs *under a project root* and exited `error: no cargo target dirs found`. No size effect. |

The growth in `baseline` is **not** a new hashed test binary per run: executable counts stayed at 11 and `unit_dirs` stayed at 30. It is **stale `*.o` files left inside the same layout-v2 unit directories** (3144 `.o` files under `debug/build/` at the end of `baseline`). `incremental/` itself barely moved (+20,480 bytes).

## 2. Toggling a test (20 cycles of edit / `cargo test` / revert / `cargo test`)

Fixture: one crate, `manytests`, with **81 tests in a single test binary** (one toggle test plus 80 dummy cases). Each cycle changed only `TOGGLE_A` ↔ `TOGGLE_B` in that one test, then reverted to the original source. The library code was unchanged.

This *does* reproduce unbounded growth, but **only on stable 1.100**. Nightly 1.102 (2026-11-23) keeps `target/` flat. On stable, `incremental/` and the test binary size stay constant; what grows is again `*.o` files inside the live unit directory (1189 `.o` after 20 cycles on stable, versus 58 `.o` on nightly LLVM and nightly Cranelift). Growth was **linear: +311,296 bytes and +58 files per cycle**.

`toggle_separate_target_dir` used a dedicated `CARGO_TARGET_DIR`, but every variant already has its own target dir, so on stable it is effectively the **unmitigated stable toggle baseline**.

| Variant | Toolchain | target/ after cycle 1 revert | after cycle 20 revert | Delta | incremental/ (start → end) | test binary | mean edit s (cycles 2–20) | mean revert s (cycles 2–20) | Stops the growth? |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `toggle_separate_target_dir` (stable baseline) | 1.100.0 LLVM | 4,091,904 | 10,006,528 | **+6,066,176** | 2,715,648 → 2,715,648 | 1,155,224 | 0.450 all-cycles; see CSV | 0.438 | **No.** This is the bug. |
| `toggle_prune_newest` | 1.100.0 LLVM | 3,936,256 | 10,002,432 | **+6,066,176** | 2,715,648 → 2,715,648 | 1,154,856 | 0.458 | 0.430 | **No.** The pile-up is inside one still-used unit dir, not extra unit dirs. |
| `toggle_sweep` | 1.100.0 LLVM | 3,936,256 | 10,002,432 | **+6,066,176** | 2,715,648 → 2,715,648 | 1,154,488 | 0.442 | 0.442 | **No.** |
| `toggle_sccache` | 1.100.0 LLVM | 3,936,256 | 10,002,432 | **+6,066,176** | 2,715,648 → 2,715,648 | 1,154,600 | 0.440 (2–20) | 0.448 (2–20) | **No.** |
| `toggle_incremental_false` | 1.100.0 LLVM | 1,523,712 | 1,585,152 | +61,440 | 0 → 0 | 1,145,880 | 0.391 all | 0.366 all | **Yes, almost.** No `incremental/`, 2 `.o` files, smallest `target/`. |
| `toggle_clean_p` | 1.100.0 LLVM | 3,936,256 (then cleaned to 4,096) | 3,936,256 | 0 (after test) | 2,719,744 → 2,719,744 after test; 0 after clean | 1,154,600 | 0.494 | 0.481 | **Yes**, by deleting the crate's artifacts after every test (next test pays a rebuild). |
| `toggle_llvm` | nightly LLVM | 3,526,656 | 3,518,464 | −8,192 | 2,306,048 → 2,297,856 | 1,159,416 | 0.431 | 0.444 | No growth to remove. |
| `toggle_checksum_freshness` | nightly, `-Zchecksum-freshness` | 3,530,752 | 3,522,560 | −8,192 | 2,310,144 → 2,301,952 | 1,160,168 | 0.453 all | 0.444 all | No extra help here: nightly was already flat, and each step still compiled 1 unit (`compiling=1`, `fresh=0`). |
| `toggle_gc` | nightly, `cargo clean gc -Zgc` | 3,526,656 | 3,518,464 | −8,192 | 2,306,048 → 2,297,856 | 1,159,304 | 0.466 | 0.454 | Removed 0 files. Global-cache gc, not `target/` unit gc. |
| `toggle_cranelift` | nightly Cranelift | 3,485,696 | 3,485,696 | 0 | 2,170,880 → 2,170,880 | 1,202,408 | 0.436 | 0.443 | No growth (nightly). See the Cranelift table. |
| `toggle_cranelift_sccache` | nightly Cranelift + sccache | 3,485,696 | 3,485,696 | 0 | 2,170,880 → 2,170,880 | 1,202,840 | 0.427 | 0.431 | Combination **works** (tests passed). No growth. Not faster in a way that would change the rebuild set. |

On every toggle variant, each edit and each revert compiled **1** unit (`compiling=1`). Cargo still rebuilds the test crate when the test source changes and when it changes back. No mitigation, including Cranelift and checksum freshness, stopped that rebuild decision.

A large “real” application tree was **not** toggled. That would have written into a project `target/` or required copying one, and the fixture already reproduced the stable 1.100 growth with a reversible local test edit that was never committed.

## 3. Cranelift vs LLVM (nightly, many tests in one binary, toggle workload)

Cranelift was enabled as a dev-only nightly opt-in:

```toml
[unstable]
codegen-backend = true

[profile.dev]
codegen-backend = "cranelift"
```

Component: `rustup component add rustc-codegen-cranelift-preview --toolchain nightly-2026-11-24`.

| Backend | `target/` (steady) | `incremental/` | Test binary | Mean edit s (cycles 2–20) | Mean revert s (cycles 2–20) | Units compiled per step | Growth over 20 cycles |
| --- | --- | --- | --- | --- | --- | --- | --- |
| LLVM nightly | 3,518,464 | 2,297,856 | 1,159,416 | 0.431 | 0.444 | 1 | none (−8,192) |
| Cranelift nightly | 3,485,696 | 2,170,880 | 1,202,408 | 0.436 | 0.443 | 1 | none |
| Cranelift + sccache (`RUSTC_WRAPPER`) | 3,485,696 | 2,170,880 | 1,202,840 | 0.427 | 0.431 | 1 | none |

What Cranelift **does** on this workload:

- Runs as a drop-in `codegen-backend` on nightly; the smoke test and all 20 cycles passed.
- Leaves a slightly **smaller** `target/` and `incremental/` than LLVM (3,485,696 vs 3,518,464, and 2,170,880 vs 2,297,856).
- Leaves a slightly **larger** test binary (1,202,408 vs 1,159,416).
- Incremental rebuild times are **the same** as LLVM, within a few milliseconds, on this 81-test crate.

What Cranelift **does not** do:

- It does **not** change Cargo's unit or fingerprint decisions. Both backends compiled 1 unit on every edit and every revert.
- It does **not** remove the stable 1.100 `*.o` pile-up; this comparison was on nightly, where that pile-up is already gone.
- It is not a substitute for `incremental = false` or `cargo clean -p` on stable.
- Combining it with `RUSTC_WRAPPER=sccache` worked, but did not shrink the rebuild set and did not beat LLVM on wall time in a meaningful way here. No separate “rustc-wrapper interception prototype” was present in this tree; sccache is the wrapper that was tested.

## 4. D: content-addressed generations in a patched Cargo (novel)

**Idea.** Cargo's freshness test is "something changed since the last build". Reverting an edit is a new change, so Cargo rebuilds and rustc writes a new object set. D keys a unit by *content*: the hash of Cargo's own fingerprint hash, the content of every source in the unit's previous dep-info, and the keys of all its dependencies. After a successful build the unit's outputs (its out dir minus `.rcgu.o`, plus its fingerprint dir) are stored under that key. A dirty unit with a known key gets the files copied back and counts as fresh: rustc never runs and no new file names appear.

**Build.** Cargo `rust-1.100.0` branch (`3acc79c`, Cargo 0.101.0) cloned to `~/Grok/cargo-target-slim-exp/src-clones/cargo-d`, patched in `src/compiler/fingerprint/mod.rs` (+246 lines, a `slim_d` module and two hooks in `prepare_target`), built with stable 1.100.0 into `~/Grok/cargo-target-slim-exp/cargo-d-bin/cargo-patched` and called by explicit path. The system cargo was not touched. The patch is saved as `cargo-slim-d/slim-d.patch`. Enable with `CARGO_SLIM_D=1 CARGO_SLIM_D_STORE=<dir>`.

**Harness.** `scripts/run_d_bench.py`, same toggle fixture (81 tests), 20 cycles of edit → `cargo test` → revert → `cargo test`, plus an *idle* `cargo test` after every revert (no source change). Per step it records: cargo's fingerprint decision (`CARGO_LOG=cargo::compiler::fingerprint=info`, in `results/d-diffs.jsonl` and `~/Grok/cargo-target-slim-exp/d-logs`), the number of real rustc invocations (the `rustc-slim` binary used as a counting pass-through with cleaning off), a before/after snapshot diff of `target/` (new paths, new inodes, changed mtimes), size and growth, tests, and a correctness check against the first build of the original source. Raw rows: [d-results.csv](d-results.csv), [d-workspace-results.csv](d-workspace-results.csv), [d-diffs.jsonl](d-diffs.jsonl).

**Does a revert re-emit files on stock Cargo? Yes, proven directly.** On every revert stock cargo logs `stale: changed .../src/lib.rs` and `dirty: FsStatusOutdated(StaleItem(ChangedFile {...}))` for both units (lib and lib-test), runs rustc twice, creates **67 new paths** (incremental session files plus objects) and replaces 4 inodes. `-Zchecksum-freshness` with `fingerprint = "content"` does not change this: the fingerprint file on disk describes the *edited* state, so the original content is still a mismatch.

| Metric (20 cycles) | stock cargo (control) | stock + checksum freshness | **D patched** | D + checksum freshness |
| --- | --- | --- | --- | --- |
| `target/` after initial build | 3,936,256 | 3,936,256 | 3,936,256 | 3,936,256 |
| `target/` after cycle 20 (= peak) | 10,158,080 | 10,158,080 | **4,091,904** | 4,091,904 |
| Growth over 20 cycles | +6,221,824 | +6,221,824 | **+155,648** | +155,648 |
| Mean growth per step (edit, revert) | 155,546 | 155,546 | **3,891** | 3,891 |
| Files in `debug/build` (start → end) | 44 → 1204 | 44 → 1204 | **44 → 73** | 44 → 73 |
| `.rcgu.o` files at end | 1189 | 1189 | **58** | 58 |
| rustc runs: edit steps / revert steps / idle steps | 40 / 40 / 0 | 40 / 40 / 0 | **2 / 0 / 0** | 2 / 0 / 0 |
| New paths per edit step / per revert step | 67 / 67 | 67 / 67 | **3.4 / 0** | 3.4 / 0 |
| New inodes per edit / revert step (files replaced in place) | 4 / 4 | 4 / 4 | 14.4 / 15 | 14.4 / 15 |
| Units dirty per edit / revert / idle step | 2 / 2 / 0 | 2 / 2 / 0 | 2 / 2 / 0 (restored, not rebuilt) | 2 / 2 / 0 |
| Mean wall per edit / revert / idle step (s) | 0.564 / 0.573 / 0.198 | 0.561 / 0.584 / 0.198 | **0.350 / 0.352** / 0.198 | 0.350 / 0.345 / 0.199 |
| Generation store (extra disk, not in `target/`) | none | none | 2.4 MB (4 generations × 2 units) | 2.4 MB |
| Disk total at peak (target + store) | 10.2 MB | 10.2 MB | **6.5 MB** | 6.5 MB |
| Tests passed / failed (all 61 steps) | 81 / 0 | 81 / 0 | 81 / 0 | 81 / 0 |
| Test names after revert equal the original | yes | yes | yes | yes |
| Test binary bytes after revert equal the original | **no** (differs every time) | no | **yes** (SHA-256 identical) | yes |
| Binary contains the right marker (`TOGGLE_B` after edit, `TOGGLE_A` after revert) | yes | yes | yes | yes |

The 3.4 new paths per edit step average a single event: the first edit (cycle 1) has no stored generation and compiles normally (2 rustc runs, 67 new paths); every later edit and revert is a restore. Restored files are replaced in place (new inode, same name), so no name accumulates. The idle step shows 0 dirty units: the restored fingerprint files are stamped with the current mtime. (An earlier build of the patch kept the stored mtime, which made the next idle build dirty again; that is fixed and the table is from the fixed build.)

**Dependency edges (3-crate workspace, `core → util → app` plus an integration test, `cargo test --workspace`, 10 cycles toggling `core` between two states).** A change in `core` dirties 9 units (all dependents).

| | stock cargo | D patched |
| --- | --- | --- |
| rustc runs over the 20 toggle steps (initial build: 24 for both) | 180 | **16** |
| `target/` initial → final (growth) | 44,752,896 → 47,185,920 (+2,433,024) | 44,756,992 → 44,949,504 (**+192,512**) |
| Mean wall per step (s) | 1.67 | 1.17 |
| Generation store | none | **49 MB** (target 44 MB): total disk is larger than stock here |
| Tests (the tests assert the state of `core`, so a wrong generation would fail) | 7 passed, 0 failed, every step | 7 passed, 0 failed, every step |
| Test names equal for the same state | yes | yes |

**Verdict on D.** The core patch works on real attempts (one design iteration: restore, then fix the mtime stamp; no failure needed the 10-attempt budget). Revert-driven growth is removed (−97.5% target growth, 0 rustc runs on reverts, byte-identical binaries), and the dirty/rebuild decision is no longer the cause of file pile-up. It does not remove the first build of each state, and it is not free in disk: the store holds up to 4 generations per unit, so for bigger outputs the *total* can exceed a stock `target/`. It is not cleanup of `target/` (nothing is deleted by size or age) but it does bound growth by storing, so Ivan should judge whether he counts it as "known".

**Soundness limits of D (not hidden).**
- The key covers Cargo's fingerprint (rustc version, flags, features, profile, dependency fingerprints), the content of every file in the unit's *previous* dep-info, and the keys of dependencies. Files a build script or proc macro reads without declaring them, native libraries, and environment variables rustc tracks in dep-info but Cargo's fingerprint does not include are not covered, so a change there could restore a stale generation.
- Local units that depend on a local `build.rs` run get no key and are never restored.
- A store write is not synchronised with a concurrent Cargo on the same store (writes go to a temp dir and are renamed; two writers of the same key are harmless; eviction removes whole entries).
- Restoring copies files and stamps them; Cargo's own hardlinks into `target/debug/` (uplifts) are re-created by its normal link step because the unit is reported fresh.
- Debug info: restored binaries reference `.o` files by name, same as any build with `split-debuginfo=unpacked`.
- A patched Cargo has to be rebased on every release.

## 4b. D with a bounded generation store (100 MB soft bar, target + store together)

**Patch change** (`cargo-slim-d/slim-d.patch`, `slim_d` module). The store now has a byte budget and global LRU eviction. Named constants: `FOOTPRINT_CAP_BYTES = 100_000_000`, `UNIT_GENERATIONS_KEEP = 4`, `CURRENT_FILE`, `COMPLETE_FILE`, `EVENTS_FILE`. Budget = `CARGO_SLIM_D_STORE_MAX_BYTES` if set, otherwise `FOOTPRINT_CAP_BYTES` minus the live `target/` size at store time. After every store, generations are evicted least-recently-*used* first (the clock is the `COMPLETE` mtime, bumped on every restore). A unit's `CURRENT` generation (the one that matches the live outputs) is never evicted; if only current generations remain, the store reports `over-budget-current-only` and stays over budget. `CARGO_SLIM_D_UNIT_KEEP` overrides the per-unit history (set to 1000 below so that only the byte budget enforces). Every store/restore/evict is appended to `<store>/EVENTS.log`.

**Harness.** `scripts/run_d_cap_bench.py` (summary: `scripts/summarize_d_cap.py`, rows: [d-cap-results.csv](d-cap-results.csv)). Size = `target/` + store after every step. Scenarios: *toggle* = the 81-test fixture, edit(B) -> revert(A) x 20; *noise* = the same plus a unique edit N_k and a revert to A each cycle, so new generations appear every cycle and a cap can actually bite; *ws* = the 3-crate workspace, `core` toggled between two states. "Reuse step" = a step whose content was built before; hit = zero rustc invocations.

| Run | final total | peak total | <= 100 MB | target / store (final) | evictions (budget) | reuse steps with 0 rustc | rustc on reuse steps | tests | A binary SHA == original |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| toggle, default budget | 6.55 MB | 6.55 MB | yes | 4.09 / 2.46 MB | 0 | **39/39** | 0 | 81/81 every step | 41/41 |
| toggle + noise, unbounded store | 34.39 MB | 34.39 MB | yes | 7.34 / 27.05 MB | 0 | 59/59 | 0 | ok | 61/61 |
| toggle + noise, budget 3.7 MB | **11.03 MB** | 11.03 MB | yes | 7.34 / 3.69 MB | **38** | **59/59** | 0 | ok | 61/61 |
| ws, default budget | 95.35 MB | 95.35 MB | yes | 45.03 / 50.32 MB | 0 | 38/39 | 7 (cycle 1 only) | 7/7 every step | n/a (names equal) |
| ws + noise, unbounded store | 237.51 MB | 237.51 MB | **no** | 47.58 / 189.94 MB | 0 | 58/59 | 7 (cycle 1 only) | ok | n/a |
| ws + noise, budget 52 MB | 100.43 MB | 100.43 MB | marginally over (+0.4%) | 47.57 / 52.86 MB | **177** | **58/59** | 7 (cycle 1 only) | ok | n/a |
| ws + noise, derived budget (100 MB - live target) | 90.90 MB | 96.72 MB | yes | 53.17 / 37.73 MB | 594 | **10/59** | **405** | ok | n/a |

**What enforced the size.**
- Toggle fixture without noise: **D alone**. Only two content states exist, so the store holds 2 generations x 2 units and never reaches any budget (0 evictions). Peak total 6.55 MB, 93% under the bar.
- Toggle + noise: **eviction**. Unbounded the store grows 1.15 MB per cycle (27 MB at cycle 20); with a 3.7 MB budget it stays at 3.69 MB with 38 evictions, and the A<->B hit rate stays **100% (59/59, 0 rustc runs on every reuse step)**, because A and B are the most recently *used* generations and only the stale noise generations are evicted. All A binaries stay byte-identical to the first build.
- Workspace: D alone gives 95.35 MB (under the bar, but the store is bigger than the target). With noise the unbounded store reaches 190 MB; a 52 MB budget (just above the two toggled generations, 50.3 MB) evicts 177 noise generations, keeps a 100% hit rate from cycle 2 on, and lands at 100.43 MB because `target/` itself grows 45.0 -> 47.6 MB from the noise edits (D does not delete the objects of generations that were *new*). That is slightly over the soft bar; smaller is only possible by making generations smaller, not by evicting more.

**A budget that is too small breaks reuse, and the derived default does that on the workspace.** `FOOTPRINT_CAP_BYTES - live target` is about 52 MB at the start but shrinks as the target grows (53 MB at the end), which is below two workspace generations, so A or B is evicted before it is reused: reuse hits fall to **10/59** and rustc runs on reuse steps rise to 405 (every step rebuilds the 9 dependent units). Size ends at 90.9 MB (peak 96.7 MB), so the bar holds but the speed gain is lost. The budget is a tunable, not a guarantee: it has to be at least the size of the generations the user toggles between. It works for the small fixture because two generations are 2.3 MB.

**Cold-start miss.** In the workspace the first revert (cycle 1) runs rustc 7 times (the dependents of `core` have no stored key for state A yet); from cycle 2 on every reuse step runs 0 rustc. Not fixed here.

## 5. Wrapper that deletes stale outputs (`rustc-slim`), known-approach baseline

Source: `rustc-slim/` (std only, 7 unit tests, clippy clean), documented in `rustc-slim/README.md` with the correctness and parallel-build risks and a table of Cargo code a patch would touch. It parses `--crate-name`, `--out-dir`, `-C extra-filename`, `-C incremental`, `--emit`, `--extern`, runs rustc, and after a successful compile unlinks the unit's `*.rcgu.o` files that existed before and were not rewritten. An optional content-hash cache reuses outputs.

Root cause found while building it: rustc names every object `<crate>[-<extra>].<cgu>.<session>.rcgu.o`, where `<session>` is `invocation_temp`, a random token that exists **only when `-C incremental` is on** (`rustc_interface/src/util.rs::build_output_filenames` → `OutputFilenames::temp_path_ext_for_cgu` in `rustc_session/src/config.rs`). Each incremental session therefore writes a new name for every codegen unit. Cargo 1.100 never clears the unit out dir; Cargo master does (`70f2154`, 2026-10-29, "Remove unit out dir before building the unit"), which is in the `rust-1.101.0` Cargo branch and not in `rust-1.100.0` (checked with `git merge-base --is-ancestor`). That is why nightly 1.102 stays flat. **On 1.101+ the wrapper is redundant.**

Toggle, stable 1.100, 20 cycles (same fixture as section 2, rerun in the same session):

| Variant | target/ cycle 1 → 20 | Files in `debug/build` | Mean edit / revert s | Tests |
| --- | --- | --- | --- | --- |
| baseline | 3,936,256 → 10,002,432 | 44 → 1175 | 0.420 / 0.413 | 81/81 |
| `incremental=false` | 1,523,712 → 1,585,152 | 17 → 17 | 0.337 / 0.336 | 81/81 |
| `cargo clean -p manytests` after each step | 3,936,256 flat | 44 → 0–44 | 0.451 / 0.448 | 81/81 |
| wrapper, clean only | 3,936,256 → 3,932,160 | 44 → 44 | 0.427 / 0.410 | 81/81 |
| wrapper, clean + reuse (hit on every step after cycle 1) | 3,936,256 flat | 44 → 44 | **0.216 / 0.208** | 81/81 |

Forward edit (3-crate workspace, 20 iterations, mean build + test s):

| Variant | target/ iter 1 → 20 | unit files | build / test s | Failures |
| --- | --- | --- | --- | --- |
| baseline | 45,035,520 → 47,468,544 | 357 → 3340 | 0.42 / 1.32 | 0 |
| `incremental=false` | 40,042,496 → 40,288,256 | 209 | 0.39 / 1.15 | 0 |
| `cargo clean -p` | 45,035,520 flat | 357 | 0.41 / 1.30 | 0 |
| wrapper, clean | 45,035,520 → 45,056,000 | **357** | 0.41 / 1.31 | 0 |
| wrapper, clean + reuse | 45,035,520 → 45,056,000 | 357 | 0.42 / 1.34 | 0 |

A first version of the wrapper missed the executable's objects (named `app.<cgu>.<session>.rcgu.o`, no extra-filename) and left 114 extra files; the rows are kept as `wb_wrap_*_v0_nobin` in `results.csv`.

**Case where cache cleaning does not help but the wrapper does:** `cargo-sweep`, unit pruning and `sccache` leave the toggle growth untouched (section 2), `cargo clean -p` and `incremental=false` stop it but lose incremental state, and only the wrapper keeps incremental compilation *and* a flat directory. On this tiny fixture incremental state is not worth anything (non-incremental is faster), so the win is size without a rebuild penalty only in principle; it was not measured on a large crate. The same property is what D has, without deleting anything.

## 6. Real project: tokio (known-approach baseline) and swarfr rerun

Project chosen by footprint: ripgrep (`3e85c6c`) default build + tests gave 698,925,056 B (6447 files, 33 test executables, 1378 tests); tokio (`0dfdc6a`, 2026-11-27) gave **2,382,635,008 B** (25,211 files, 199 test executables, 1607 tests), so tokio was used. Command: `cargo test -p tokio --features full --lib --tests --no-fail-fast` (doctests excluded) on stable 1.100.0, in `~/Grok/cargo-target-slim-exp/src-clones/tokio`. All settings were passed by environment variable or `--config`, and no tracked file was changed (`git status` shows only an ignored `Cargo.lock` that Cargo generated). Peak is the maximum of in-flight samples (every 8 s) and the final size. Data: [large-results.csv](large-results.csv).

| Config | Peak = final `target/` (bytes) | Build s | Test s | Tests | < 1 GB peak |
| --- | --- | --- | --- | --- | --- |
| default | 2,382,635,008 | 22.1 | 68.9 | 1607 / 0 failed | no |
| `incremental=false` | 1,244,319,744 | 14.6 | 64.3 | 1607 / 0 | no |
| deps `debug=0` (`profile.dev.package."*".debug=0`) | 2,311,651,328 | 21.8 | 69.4 | 1607 / 0 | no |
| `debug=line-tables-only` | 1,807,060,992 | 18.1 | 69.1 | 1607 / 0 | no |
| `debug=0` | 1,509,634,048 | 18.0 | 69.5 | 1607 / 0 | no |
| `split-debuginfo=packed` | 5,163,921,408 | 29.2 | 71.2 | 1607 / 0 | no (worse) |
| `split-debuginfo=off` | 2,349,080,576 | 21.4 | 70.4 | 1607 / 0 | no |
| **`incremental=false` + `debug=0`** | **673,816,576** | **14.2** | 68.9 | 1607 / 0 | **yes** |
| `incremental=false` + `line-tables-only` + `split-debuginfo=off` | 753,729,536 | 18.7 | 68.8 | 1607 / 0 | yes |

The best combination reaches **674 MB peak (−72%)** with all tests passing and build time **−36%** (22.1 → 14.2 s); test time is dominated by running the tests and is unchanged. This is entirely known-approach configuration. Not run, because the plan changed to novel approaches: wrapper, sccache cold/warm, nightly build-dir and swarfr on tokio.

**swarfr, correct invocation.** The earlier "no cargo target dirs found" was a harness bug: swarfr accepts a target dir directly but only if cargo's `CACHEDIR.TAG` is present, and the harness had pre-created the directory, so cargo never wrote the tag. The harness now lets cargo create it and runs `swarfr status <target>` and `swarfr run <target> --min-age 0` (lossless compress/dedupe passes only). Result on the forward-edit workspace (45,039,616 → **27,029,504 B, −40%**, 3340 files unchanged, 20/20 iterations with tests passing). It saves space but keeps every file, and its report flags `PROJECT GONE` for this fixture path. swarfr was not rerun on tokio.

## 7. Every item: known approach or novel

| Item | Verdict | Why |
| --- | --- | --- |
| `incremental=false`, `debug=0`/`line-tables-only`, `split-debuginfo`, `profile` settings | **Known, violates** | standard Cargo config |
| `cargo clean -p`, `cargo-sweep`, unit-dir pruning, `cargo clean gc -Zgc` | **Known, violates** | cleanup / pruning |
| separate `CARGO_TARGET_DIR`, nightly `build-dir` | **Known, violates** | standard Cargo config |
| `sccache`, `-Zchecksum-freshness` | **Known, violates** | caching / existing Cargo flag |
| Cranelift backend | **Known, violates** | backend swap |
| swarfr compress/dedupe | **Known, violates** | post-hoc compaction (Ivan's own tool) |
| `rustc-slim` stale-`.o` deletion | **Known, violates** | cleanup |
| `rustc-slim` content-hash reuse | Close to **known** | sccache-style output cache, only per unit and local |
| E (collapse `.d` files) | **Novel**, not worth building | `.d` is 0.03–0.37% of `target/` (see below) |
| D (content-addressed generations in Cargo's fingerprint) | **Novel**, measured | not cleanup, no flag, no backend swap; closest known idea is checksum freshness, which does not help |
| A, B, C | **Novel**, not built | section 9 |

**E, measured honestly.** Disk blocks by file type in the final `target/` of each run: toggle baseline 1217 files, `.d` 2 files = 8 KiB = **0.03%**, `.rcgu.o` 1160 files = **83.4%**; forward-edit baseline: `.d` 26 files = 144 KiB = **0.19%**, `.o` 3144 files = 43.2%; `incremental=false`: `.d` 0.37%, `.o` 4.8%. Cargo’s own fingerprint files are 0.2–1.2% (120 files, 480 KiB in the forward run). Collapsing the `.d` files into one store cannot change growth by more than a fraction of a percent, and Cargo reads every unit's dep-info for freshness, so the wrapper would also have to keep serving it. **E does not help; not built.**

## 8. Pending

Not done, by priority change: D deep check was done first as asked. Still pending: B, C and A prototypes, the combinations A+B, A+C, B+C, A+B+C (and D with them), and the wrapper/sccache/nightly/swarfr rows on tokio. Ivan has not picked which of A/B/C to build first.

## 9. Novel directions (sketches, nothing built)

Pointers are to rust-lang/rust and cargo at the commits named above; line numbers drift, names do not.

**(A) Virtual target filesystem** (one generation per output slot).
- *Idea:* cargo and rustc write normally; the filesystem maps a unit's `<crate>[-extra].<cgu>.<session>.rcgu.o` to a slot `<crate>.<cgu>` (the session token stripped). Writing a new session replaces the slot; stale outputs never exist. Optional content dedupe with APFS `clonefile`.
- *Where:* naming is `OutputFilenames::temp_path_ext_for_cgu` (`rustc_session/src/config.rs`), `invocation_temp` from `rustc_interface/src/util.rs::build_output_filenames`; objects are hard-linked from the incremental dir by `rustc_incremental::persist::work_product`; Cargo hard-links and renames in `src/compiler/mod.rs` (`link_targets`, the `rustc()` work closure) and takes `flock` locks in the layout (`src/compiler/layout.rs`).
- *Feasibility:* **blocked on this Mac under the stated rules.** FUSE needs macFUSE (a system extension); an NFS loopback server needs a server crate (new crate) or a hand-written NFSv3/v4 server (large); File Provider is for cloud sync, not a general POSIX FS. In a Lima VM FUSE is possible (libfuse C, or the `fuser` crate, which needs approval); platform differs (Linux, different linker, no APFS clones).
- *Risks:* hard links and rename semantics, mtime semantics that Cargo's freshness depends on, `flock`, `fsync`, 3–10× metadata latency, debugger paths.

**(B) Custom rustc driver emitting codegen units into fixed-name slots.**
- *Idea:* the random `invocation_temp` is the only thing that makes object names unique, and it exists only with incremental on. A driver that builds the same `OutputFilenames` with `invocation_temp = None` (the constructor `OutputFilenames::new` takes it as an argument) writes `<crate>.<cgu>.rcgu.o` in place, so no superseded names exist; optionally skip re-emitting unchanged CGUs by comparing work-product hashes.
- *Where:* `rustc_driver::Callbacks::config` (`rustc_driver_impl/src/lib.rs`) to set `override_queries` on `output_filenames` (`rustc_interface/src/interface.rs::Config`); `rustc_codegen_ssa/src/back/write.rs` (`start_executing_work`, `copy_all_cgu_workproducts_to_incr_comp_cache_dir`, `execute_copy_from_cache_work_item`) for emission and the incremental hard links; `rustc_incremental::persist::work_product`.
- *Feasibility:* **medium-high.** std-free of external crates (rustc crates come from the sysroot), but it needs `#![feature(rustc_private)]`, the `rustc-dev` component and a nightly (or `RUSTC_BOOTSTRAP=1`) pinned to the exact rustc it drives, so it cannot be a stable-1.100 wrapper. Unknown to verify first: whether `link_or_copy` of a work product onto an existing name replaces it atomically while a linker still holds the old one.
- *Risks:* rustc-internal API churn every nightly; in-place overwrite races between parallel CGU writers and the linker; debug-map consistency.

**(C) Persistent test host with hot-patched test code.**
- *Idea:* one stable test binary per crate; each edit compiles only the changed test code as a dylib and loads it (new file name per generation, old image unloaded and then deleted by the host), subsecond-style, instead of relinking a new test binary.
- *Where:* `library/test/src/lib.rs` (`test_main`, `test_main_static`) and `rustc_builtin_macros/src/test_harness.rs` (generates `main` that calls it) for the harness; Cargo `CompileMode::Test` units and `--message-format=json` to find outputs; the dylib needs `-C prefer-dynamic` and the same rustc.
- *Feasibility:* **medium for lib unit tests of one crate, low for integration tests and generics across the boundary.**
- *Risks:* Rust has no stable ABI; statics, TLS and `dlclose`; macOS dyld caches by path; tests that rely on process-wide state; the host must track and delete superseded dylibs, so disk growth is moved, not removed.

**Combinations (planned protocol, not run).** Same toggle scenario and metrics, one table and chart with the individual runs. Expected compatibility, to be confirmed by measurement:
- **B + D:** compatible in principle. D already avoids running rustc on reverts; B would shrink what a *first* build of a state leaves behind. D's restore copies the out dir, so the in-place names help it.
- **A + D:** A makes D's store and the out dir the same virtual slot space; the benefit overlaps (both remove superseded generations), likely redundant.
- **A + B:** largely redundant (both give fixed-name slots), A also covers Cargo's own files.
- **C + anything:** C bypasses relinking and target growth for tests at the source, so B and D matter only for non-test units; with C active, B's slots would apply only to the dependency crates.
- Best combination, and the comparison against the known baselines, will be named only after measurement. Platform note for any run involving A: Lima VM (Linux), so absolute numbers are not comparable with the Mac rows.


## What to use, in order, for this pain (known approaches; see section 4 for the novel one)

1. **On stable 1.100:** `incremental = false` for test-heavy loops, or a dedicated `CARGO_TARGET_DIR` for test runs that you can delete, or `cargo clean -p <crate>` when you can afford the rebuild. Those are the only measured levers that actually stop the `*.o` growth.
2. **`debug = "line-tables-only"`** (and `debug = 0` on deps) shrinks the starting `target/` and `incremental/`, but does not stop the file pile-up while incremental is on.
3. **Nightly 1.102 (2026-11-23)** already keeps the toggle workload flat; prefer measuring there before adding more cleaners.
4. **Do not expect** `cargo-sweep --stamp/--file`, pruning “old” unit dirs, `sccache`, `cargo clean gc -Zgc`, or `-Zchecksum-freshness` to cap this particular growth. The first two do not see `*.o` files inside a still-used unit; gc is for the global cache; checksum freshness does not change the rebuild of the edited test crate.
5. **Cranelift** is a fine nightly dev opt-in if you want that backend, but it is not the fix for `target/` growth.

## How to rerun

```sh
export PATH="/opt/homebrew/bin:$PATH"
python3 cargo-target-slim/scripts/run_bench.py
python3 cargo-target-slim/scripts/run_toggle_bench.py
python3 cargo-target-slim/scripts/run_bench.py wrapper          # needs rustc-slim built into ~/Grok/cargo-target-slim-exp/slim-bin
python3 cargo-target-slim/scripts/run_toggle_bench.py wrapper
python3 cargo-target-slim/scripts/run_d_bench.py stock checksum patched patched_checksum   # needs cargo-d-bin/cargo-patched
python3 cargo-target-slim/scripts/run_d_bench.py workspace stock patched
python3 cargo-target-slim/scripts/run_large_bench.py probe && python3 cargo-target-slim/scripts/run_large_bench.py run tokio
```

`run_toggle_bench.py` appends and does not wipe `results.csv`.
