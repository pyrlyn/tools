# Cargo `target/` growth measurements

Measured on Ivan's Mac (Apple Silicon, APFS) on 28–29 November 2026, Europe/Kiev (UTC+2).
Toolchains: **rustc 1.100.0** (`0ef1bc386`, 2026-11-09) / **cargo 1.100.0** (`3acc79c0c`, 2026-11-05), and **rustc 1.102.0-nightly** (`20fe935d5`, 2026-11-23) with `rustc-codegen-cranelift-preview` installed for that nightly.

The harness is `scripts/run_bench.py` (forward-edit loops) and `scripts/run_toggle_bench.py` (edit a test, `cargo test`, revert, `cargo test`). Raw data: [results.csv](results.csv), [toggle-results.csv](toggle-results.csv), [cap-log.jsonl](cap-log.jsonl), [peak.json](peak.json), [peak-toggle.json](peak-toggle.json). Experiment artifacts lived under `~/Grok/cargo-target-slim-exp`, not `/tmp`. No other repositories were modified. No pull request was merged.

## Disk cap

| Rule | Value | What happened |
| --- | --- | --- |
| Hard cap | **50 GB SI** (`50_000_000_000` bytes), covering experiment target dirs, the experiment sccache dir, `~/.cargo/registry` growth vs the start baseline, and a RAM disk if one had been used (none was) | Never approached |
| Free-disk floor | Below **20 GiB** free, clean only caches and this job's artifacts, never other project `target/` dirs | Free space stayed at **95.4–96.7 GiB**; no cleanup was required |
| Cap checks | 425 lines in `cap-log.jsonl` (before each variant and each iteration/cycle) | **0 enforcement events**, **0 stops** |
| Peak actually reached | **667,987,968 bytes** (637.04 MiB) at 2026-11-29 00:07:56 +02 | Registry delta vs baseline: 49,115,136 bytes; experiment root 618,872,832 bytes; sccache 6,766,592 bytes |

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

## What to use, in order, for this pain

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
```

`run_toggle_bench.py` appends and does not wipe `results.csv`.
