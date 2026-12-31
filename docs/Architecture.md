---
title: Architecture
tags:
  - tools
  - architecture
---

# Architecture

The repository has three independent parts. They share no code.

```mermaid
flowchart LR
    consumer["Consumer repository<br/>mise.toml pin + justfile"] -->|"mise exec -- ptools ..."| cli["ptools<br/>src/ptools/cli.py"]
    cli --> cache["cargo-cache"]
    cli --> swarfr["swarfr"]
    cli --> sweep["cargo-sweep"]
    cli --> fs["target directory<br/>size on disk"]
    list["tools/list.py<br/>uv script"] --> gh["gh CLI"]
    bench["cargo-target-slim/scripts"] --> cargo["cargo, rustc,<br/>prototypes and patches"]
    bench --> results["cargo-target-slim/results"]
```

## ptools

`ptools` is one module, [src/ptools/cli.py](../src/ptools/cli.py). The console script
`ptools` (declared in [pyproject.toml](../pyproject.toml)) and `python -m ptools`
([src/ptools/__main__.py](../src/ptools/__main__.py)) both call `main`.

Control flow:

1. `main` reads the first argument and dispatches to `cache`, `swarfr`, `sweep` or prints the
   CPU count. `-h`, `--help` and `help` print the usage text. Anything else prints the usage
   text to standard error and returns 2.
2. A subcommand builds the command line of the external tool. The program comes from an
   environment variable (`PTOOLS_CARGO_CACHE`, `PTOOLS_SWARFR`, `PTOOLS_CARGO_SWEEP`) or from a
   default. The value is split on whitespace, so it may carry arguments.
3. `run` starts the tool with `subprocess.run`, with standard input, output and error
   inherited, and returns its exit code.
4. The subcommand maps that exit code to its own. See [[Usage#Exit codes]].

Design decisions stated in the code and the repository rules:

- **Standard library only.** `pyproject.toml` declares no dependencies. Consumers install the
  package from git with uv, so an install stays small and quick.
- **Arguments are parsed by hand.** There is no `argparse`; each subcommand checks its own
  arguments and falls back to the usage text.
- **Optional tools degrade to a no-op.** `swarfr` and `sweep` check with `on_path` whether the
  tool exists and is executable before running it. If not, they print how to get it and return 0,
  so a recipe that calls them does not fail on a machine without the tool. `cache` has no such
  check: a missing `cargo-cache` is an error.
- **Same behavior as the earlier Rust binary.** The module docstring states that behavior and
  exit codes match the former Rust binary. The exception is `swarfr`, which refuses unknown options
  and a missing directory that was named, so that a typo does not pass as success.
- **Exit codes stay in 0..255.** `run` turns a child killed by a signal into 1, and `exit_code`
  turns any value outside 0..255 into 1.

The target directory is `CARGO_TARGET_DIR` when set, otherwise `target` relative to the current
directory. `cache` measures it with `dir_size`, which adds up regular files and does not follow
symbolic links, and prints it with `human` in binary units (B, KiB, MiB, GiB, TiB).

## tools/list.py

A single-file script with inline uv metadata (`questionary` is its only dependency). It calls
the `gh` command for every GitHub operation and keeps no state of its own. See
[[Modules#tools/list.py]].

## cargo-target-slim

Python benchmark scripts create fixture projects, run `cargo build` and `cargo test` under
different settings and write CSV and JSON files to `cargo-target-slim/results`. Three small Rust
crates and three Cargo patches are the things being measured. See [[Modules#cargo-target-slim]]
and the [[cargo-target-slim/README|cargo-target-slim README]].
