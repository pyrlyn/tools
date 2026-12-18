---
title: cargo-slim research results
tags:
  - tools
  - research
---

# cargo-slim research results

Date: 2026-11-29. Machine: M3 Max Mac, macOS. Toolchains: Cargo 1.100 (stock) and nightly-2026-11-24.
Fixtures: `toggle` (single crate, 81-test binary, 20 edit/revert cycles) and `ws` (workspace, 7 tests, 20 cycles).
Size = peak size of `target/` plus the D store. Time = seconds per edit+revert cycle.
Full tables: `cargo-target-slim/RESULTS.md` (PR pyrlyn/tools#18); bounded store: PR pyrlyn/tools#17.

## What D2 is

D2 is not a codegen backend. Code generation stays LLVM unless Cranelift is selected separately.
D2 is a patched Cargo (`cargo-slim-d/slim-d2.patch`, nightly port `slim-d2-nightly.patch`):

- D (first version): the fingerprint is a hash of the source contents instead of mtimes. A generation store keeps
  earlier compiled outputs per unit. When a file returns to content Cargo has already compiled (revert), the old
  artifacts are restored instead of running rustc.
- D2 adds a hard-linked store (no copies), lazy keys, and restore without rewriting stamps.
- `d2nn` = D2 ported to nightly Cargo and run with nightly rustc (`-Zembed-metadata=no`).

Compared with stock Cargo: a revert runs rustc 0 times instead of recompiling, the binary after rollback is
byte-identical (stock is not on macOS), and the cycle is about 2x faster. D2 alone does not shrink `target/`.
The space savings come from nightly and from the known incremental/debug settings.

## Winner: `d2nn_inc0_debug0` (nightly D2 Cargo + incremental=off + debug=0)

This is a combination of novel (D2) and known settings.

| fixture | size | s/cycle | stock size / s | tests | identical binary |
|---|---|---|---|---|---|
| toggle | 2.31 MB | 0.318 (verify 0.311) | 10.16 MB / 0.834 | 81/81 | yes |
| ws | 32.05 MB | 1.267 (verify 1.247) | 49.86 MB / 2.772 | 7/7 | yes |
| toggle_noise | 4.56 MB | 0.824 | | ok | yes |
| ws_noise | 44.45 MB | 2.831 | 54.94 MB / 5.626 | ok | yes |

Best purely novel option (`d2nn`, default profile): toggle 4.83 MB / 0.322 s, ws 39.28 MB / 1.306 s.

## Why incremental is off

With D2 a revert never runs rustc, so the incremental cache is dead weight on disk.
Run on 2026-11-29 15:02 (Kyiv), same session, D2 nightly + debug=0:

| fixture | incremental=off | incremental=on |
|---|---|---|
| toggle | 2.31 MB / 0.344 s | 4.46 MB / 0.343 s |
| ws | 32.05 MB / 1.428 s | 35.95 MB / 1.305 s |

Size is deterministic. Times are within run-to-run variance: the same `inc=off` config measured 1.247 to 1.428 s
across sessions. Tests are green and the binary is identical in both. Variant `d2nn_debug0` is in `claude_bench.py`.
With default debug info: `d2nn_inc0` ws 34.86 MB / 1.280 s vs `d2nn` 39.28 MB / 1.306 s.

## Cranelift (nightly-2026-11-24)

Recommendation: skip Cranelift for these workloads.

| config | toggle MB / s | ws MB / s |
|---|---|---|
| D2 + Cranelift + inc off + debug 0 (fastest Cranelift) | 2.53 / 0.319 | 33.89 / 1.290 (+1.8% time, +6% size vs winner) |
| D2 + Cranelift + inc off | 2.93 / 0.324 | 36.04 / 1.297 |
| D2 + Cranelift | 4.94 / 0.321 | 39.86 / 1.318 |
| Cranelift + inc off + debug 0, no D2 (best Cranelift without D2) | 1.20 / 0.632 | 26.31 / 1.695 (+34% time, -18% size) |
| Cranelift + inc off | 1.48 / 0.598 | 27.87 / 1.650 |
| Cranelift + debug 0 | 3.34 / 0.645 | 30.15 / 1.805 |
| Cranelift default | 3.49 / 0.865 | 31.59 / 2.850 |
| LLVM + inc off (reference) | 1.44 / 0.610 | 27.37 / 1.655 |

- Settings sweep (ws): opt-level 1/2/s, deps on LLVM, `debug = "line-tables-only"`, `split-debuginfo = "off"` and
  `codegen-units = 16` are all within noise of the default (~2.75-2.85 s, 31-32 MB).
  `codegen-units = 1` is slightly better at 30.9 MB / 2.71 s.
- In cg_clif, opt-level 1/2/3/s/z all map to the same `speed_and_size`; only MIR opts differ.
- LLVM with the same settings is equal or slightly better. Codegen is not the bottleneck on these fixtures.
- On macOS Cranelift forces panic=abort, so a panicking test kills the whole test binary.

## Bounded D store (PR pyrlyn/tools#17)

An LRU budget for old generations, which never evicts the current one. 100 MB (`target/` plus store) is a soft
target, not a hard ceiling. toggle 6.55 MB; ws 95.35 MB; ws+noise with a 52 MB budget 100.43 MB (58/59 reverts
reused). A budget that is too small (100 MB minus target) evicts the A/B generations: only 10/59 reverts reused,
405 rustc runs.

## Tried and discarded

- C (dlopen test host): 110-243 ms load vs 7-10 ms for a normal exec, and no size win.
- B (rustc driver with fixed temp names): byte-identical binaries and ~30% faster without D2, but nothing on top
  of D2.
- D2 + Cranelift: no gain over D2 on LLVM.
- zlib compression of generations: about 10% less space at a time cost.
- A (virtual FS): not run; it needs permission for the `fuser` crate or macFUSE in Lima.

## Process

Claude Code 2.1.304 iterated autonomously with model `claude-opus-5-5`. Fable 5.2 was not available; only
`claude-fable-5-1` resolved. It plateaued after rounds R5-R7 (best ws score 0.371 -> 0.323 -> 0.294).
Experiment disk peak was about 29 GB of the 50 GB cap.
