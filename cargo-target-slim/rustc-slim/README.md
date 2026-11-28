# rustc-slim

A prototype `build.rustc-wrapper` written with the standard library only (no crates).
It exists to answer one question: can a wrapper keep a Cargo layout-v2 `build/<pkg>/<hash>/out/`
directory from accumulating stale objects, without giving up incremental compilation?

## What it does

Cargo runs `rustc-slim <rustc> <args...>`. For a real compile (`--crate-name` and `--out-dir`
present) the wrapper:

1. lists the unit's `--out-dir`;
2. optionally replays a cached output (`RUSTC_SLIM_REUSE=1`, see below);
3. otherwise runs rustc, forwarding stderr line by line so Cargo's JSON artifact messages keep
   their order (pipelined builds depend on that), and preserves the exit code;
4. after a **successful** compile removes the unit's `*.rcgu.o` files that existed before and were
   not rewritten by this compile. Stale files are deleted one by one with `unlink`; nothing is
   renamed or half-written. Deletion only happens when the compile produced at least one new object,
   so a compile that emitted nothing can never empty the directory.

Anything that is not a compile (`-vV`, `--print ...`, no `--out-dir`) is passed through untouched.

Parsed arguments: `--crate-name`, `--out-dir`, `-C extra-filename=`, `-C incremental=`, `--emit`,
`--extern`, the first `*.rs` input; both `--flag value` and `--flag=value` forms.

## Why `.o` files pile up on stable 1.100

With `-C split-debuginfo=unpacked` (the macOS dev default) rustc keeps the codegen-unit objects next to
the output as `<crate>[-<extra>].<cgu>.<session>.rcgu.o`. Every incremental session uses a new
`<session>` token, so a unit that is rebuilt again and again keeps one full set of names per session
(hard links into `incremental/`, so the data is shared, but the names, directory entries and every
changed object stay). Cargo 1.100 does not clear the out dir; Cargo master does since
`70f2154` ("fix: Remove unit out dir before building the unit", 2026-10-29), which is in the
`rust-1.101.0` cargo branch and not in `rust-1.100.0`. So on 1.101+ this wrapper's cleaning is redundant.

## Build and use

```sh
cargo +1.100.0 build --release          # in this directory; std only, no network needed
# one-off, no files in the project:
RUSTC_WRAPPER=$PWD/target/release/rustc-slim cargo test
# or persistent, in .cargo/config.toml:
#   [build]
#   rustc-wrapper = "/abs/path/to/rustc-slim"
```

| Variable | Meaning |
| --- | --- |
| `RUSTC_SLIM_CLEAN` | `0` turns off stale-object removal (default on) |
| `RUSTC_SLIM_REUSE` | `1` enables the content-hash output cache (default off) |
| `RUSTC_SLIM_CACHE` | cache directory; required for reuse |
| `RUSTC_SLIM_KEEP` | cache entries kept per unit (default 4) |
| `RUSTC_SLIM_LOG` | file receiving one tab-separated line per action (compile, clean, reuse-store, reuse-hit) |
| `RUSTC_SLIM_INNER_WRAPPER` | another wrapper to run between us and rustc, for example sccache |

## Optional reuse by content hash

Key = hash of: rustc path, size and mtime; every argument; the current directory; all `CARGO*`
variables except `CARGO_MAKEFLAGS`; the value of every `# env-dep:` variable from the previous
dep-info; the contents of every source in the **previous** dep-info of this unit; the contents of every
direct `--extern` file. On a hit the stored outputs (everything for that unit except `.rcgu.o`) and the
recorded rustc stderr are restored (copy then `rename`, so every file appears atomically) and rustc is
not started. Units whose input lives under `~/.cargo/registry`, `~/.cargo/git` or `/rustc/` are never
cached. Entries are stored only if no source changed while rustc was running.

## Correctness risks

- **Debug info.** A restored or older test binary keeps a debug map to `.o` files that were later
  deleted. Running tests is unaffected, but `lldb`/`dsymutil` lose DWARF for those units. This only
  matters with `split-debuginfo=unpacked`; `packed` and `off` have no such dependency.
- **Reuse key is not complete.** Native libraries (`-l`, `-L native=`), files read at run time by
  proc macros or `build.rs` outputs not listed in dep-info, and the linker version are not hashed. A change
  to those that does not touch the hashed inputs gives a stale hit. Keep reuse off in CI.
- **First compile has no prior dep-info.** The key is then derived from the fresh dep-info after the
  compile, which is why entries are skipped when a source mtime is newer than the compile start.
- **Cargo wipes the out dir first on newer Cargo** (the commit above). Then the previous dep-info is
  gone before the wrapper runs, so reuse cannot find a source list: it would have to keep its own copy.
- **Hash width.** Two SipHash-1-3 streams (128 bits), not a cryptographic hash; fine against accidents,
  not against an adversary.
- **Diagnostics replay.** On a hit warnings are printed again from the recorded stderr, like after a
  rebuild; Cargo's own "fresh unit" cache is bypassed for that unit.

## Parallel-build risks

- Cargo runs many rustc processes at once, but each unit has its own out dir (layout v2) and its own
  `extra-filename`; the wrapper only touches files whose names carry that unit's crate name or hash, so
  concurrent units do not interfere. The incremental directory is never touched: rustc owns it and locks
  its session dirs.
- Two cargo processes on the same target dir are serialised by Cargo's build locks; the wrapper adds
  no lock of its own. A tool that compiles the same unit outside Cargo's lock (for example an
  IDE running `cargo check` with identical flags and hashes) could race with the listing/deletion step;
  deleting a file another rustc is about to link is the worst case and shows up as a failed build, not
  a wrong binary. Check units have different hashes, so the usual rust-analyzer setup is not affected.
- Cache writes go to `<key>.tmp-<pid>` and are renamed into place; eviction removes only whole entries.
  Two builds storing the same key concurrently are harmless (the second sees the first and skips).
- A wrapper replaces `build.rustc-wrapper`, and Cargo supports only one. Use
  `RUSTC_SLIM_INNER_WRAPPER=sccache` to stack them.

## Where a Cargo patch would go

Line numbers refer to rust-lang/cargo `dbaabd2` (master, 2026-11-28, Cargo 0.103).

| File | Place | What a patch would change |
| --- | --- | --- |
| `src/compiler/layout.rs` | `Layout::new` (216), `BuildDirLayout::{deps,build_unit}` (440, 513) | where `build/<pkg>/<hash>/out` lives; a place for per-unit state such as a manifest of owned files |
| `src/compiler/build_runner/compilation_files.rs` | `out_dir_new_layout` (304), `fingerprint_dir` (312), `incremental_dir` (333), `outputs`/`calc_outputs` (454, 543) | the authoritative list of a unit's outputs: the list a Cargo-side cleaner would keep, and delete the rest |
| `src/compiler/mod.rs` | `rustc()` work closure (317, 409-470) | already wipes the out dir before the build when the new layout is on (`70f2154`); the place to delete superseded files instead of the whole directory |
| `src/compiler/fingerprint/mod.rs` | `prepare_target` (463), `calculate_normal` (1552), `dep_info_loc` (2002), `compare_old_fingerprint` (2016) | freshness: a content-hash fingerprint (`-Zchecksum-freshness`) and output reuse would hook in here |
| `src/compiler/mod.rs` | `add_codegen_incremental` (2016) | per-unit `-C incremental=` path |
