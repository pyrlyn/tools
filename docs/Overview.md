---
title: Overview
tags:
  - tools
  - overview
---

# Overview

`pyrlyn/tools` holds development helpers shared by pyrlyn Rust and Swift repositories. It
replaces recipes and scripts that several repositories carried as copies in their justfiles.

## What is in the repository

| Part | State |
| --- | --- |
| `ptools`, a Python command line tool | Works. Four subcommands: `cache`, `swarfr`, `sweep`, `cpus`. See [[Usage]]. |
| `tools/list.py`, an interactive bulk pull request merger | Works as a standalone uv script. It is not part of the `ptools` package. See [[Modules#tools/list.py]]. |
| `cargo-target-slim/`, a research harness | Measurements are finished and written up. Two of its prototypes were compiled and smoke-tested but not benchmarked. See [[Modules#cargo-target-slim]]. |
| Swift helpers | None. The [README](../README.md) states that nothing is shared for Swift yet. |

## Who it is for

Maintainers of pyrlyn repositories that build with Cargo. A consumer repository pins this
repository in its `mise.toml`, mise installs `ptools` from git with uv, and the consumer's
justfile calls `mise exec -- ptools ...`. [[consuming]] describes the pin and the recipes.

According to the [README](../README.md), `ptools cache` and `ptools swarfr` replace recipes of
the same names in cox, ketch and rtok, and `ptools cpus` replaces a shell snippet in rtok.

## Rules that shape the code

These come from [AGENTS.md](../AGENTS.md) and [CONTRIBUTING.md](../CONTRIBUTING.md):

- `ptools` uses only the Python standard library at run time, because consumers install it
  from source.
- All Python in the package is strictly typed and must pass `mypy --strict`.
- A tool is added only when at least two repositories carry the same code, or a second
  repository moves onto it in the same series of pull requests.
- Consumers pin a tag or a commit SHA, so the behavior of a released tag is never changed. A new
  version gets a new tag.

## Related pyrlyn repositories

- [pyrlyn/ci](https://github.com/pyrlyn/ci) holds the shared CI workflows. They do not live
  here.
- [pyrlyn/.github](https://github.com/pyrlyn/.github) holds the organization rules that
  [CONTRIBUTING.md](../CONTRIBUTING.md) refers to and the Renovate configuration that
  [renovate.json](../renovate.json) extends.
- `ptools swarfr` runs the separate `swarfr` tool. Its hint for a missing binary is
  `ketch install swarfr`.

## External tools that `ptools` wraps

`ptools` does not bundle or install these. Each one is looked up when the subcommand runs.

| Subcommand | Tool | When the tool is missing |
| --- | --- | --- |
| `cache` | `cargo-cache` | error, exit code 1 |
| `swarfr` | `swarfr` | prints a hint, exit code 0 |
| `sweep` | `cargo-sweep` | prints a hint, exit code 0 |
