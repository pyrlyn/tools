---
title: Usage
tags:
  - tools
  - guide
---

# Usage

How to install `ptools` in another repository is covered by [[consuming]]. This note is the
reference for the command itself. Everything here is taken from
[src/ptools/cli.py](../src/ptools/cli.py) and [tests/test_cli.py](../tests/test_cli.py).

```text
ptools cache [--autoclean | --dry-run]
ptools swarfr [TARGET_DIR]
ptools sweep [--days N] [--dry-run] [DIR]
ptools cpus
ptools -h | --help | help
```

## cache

Runs `cargo-cache`.

| Invocation | What runs | Then |
| --- | --- | --- |
| `ptools cache` | `cargo-cache` (sizes of `CARGO_HOME`, nothing deleted) | prints the size of the target directory |
| `ptools cache --autoclean` | `cargo-cache --autoclean` (drops extracted crate and git checkouts, keeps the archives) | nothing |
| `ptools cache --dry-run` | `cargo-cache --autoclean --dry-run` | nothing |

The size line is `target: <size> (<directory>)`, for example `target: 2.0 KiB (target)`, or
`target: (missing)` when the directory does not exist. Any other argument, or two flags
together, is a usage error.

## swarfr

Runs `swarfr run <directory>` for a lossless cleanup of the target directory. The directory is
the first argument, or the target directory when there is none.

- When `swarfr` is not found, it prints `swarfr not found; install it with: ketch install swarfr`
  and succeeds.
- When no directory was named and the target directory does not exist, it does nothing and succeeds.
- When the named directory does not exist, it prints `ptools swarfr: not a directory: <directory>` and
  fails with exit code 2, also when swarfr is not installed.
- An option or a second argument is a usage error.
- swarfr's exit code 2 means there was nothing to do and is treated as success.

## sweep

Runs `cargo-sweep sweep --recursive --time <days> [--dry-run] <directory>`, which removes build
artifacts not used for that many days.

| Argument | Meaning |
| --- | --- |
| `--days N` | Age threshold in days. Default: `PTOOLS_SWEEP_DAYS`, or 1. Must be a whole number that fits in 32 bits. |
| `--dry-run` | Only report. |
| `DIR` | Directory to search recursively. Default: `.` |

When `cargo-sweep` is not found, it prints
`cargo-sweep not found; add "cargo:cargo-sweep" = "0.8.0" to mise.toml` and succeeds.

## cpus

Prints the number of logical CPUs usable by the process.

## Environment

| Variable | Meaning | Default |
| --- | --- | --- |
| `PTOOLS_CARGO_CACHE` | cargo-cache command | `cargo-cache` |
| `PTOOLS_SWARFR` | swarfr command | `swarfr` |
| `PTOOLS_CARGO_SWEEP` | cargo-sweep command | `cargo-sweep sweep` |
| `PTOOLS_SWEEP_DAYS` | default age threshold in days for `sweep` | `1` |
| `CARGO_TARGET_DIR` | target directory | `target` in the current directory |

The three command variables are split on whitespace, so they may contain arguments. A path
that contains spaces cannot be given this way.

## Exit codes

| Code | When |
| --- | --- |
| 0 | Success, including the no-op cases of `swarfr` and `sweep`. |
| 1 | The external command could not be started, was killed by a signal, or returned a code outside 0..255. |
| 2 | Usage error: unknown subcommand or flag, or a missing value for `--days` (the usage text goes to standard error); or a `--days` value that is not a whole number or a named `swarfr` directory that does not exist (a one-line message goes to standard error). |
| other | The exit code of the external command, passed through. |

## Example

From a consumer's justfile (see [[consuming#Recipes]]):

```just
cache:
    mise exec -- ptools cache

sweep-dry:
    mise exec -- ptools sweep --dry-run
```

## Other tools in this repository

- `tools/list.py`, the bulk pull request merger: [[Modules#tools/list.py]].
- The `cargo-target-slim` harness: [[Modules#cargo-target-slim]].
