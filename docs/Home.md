---
title: pyrlyn/tools documentation
tags:
  - tools
  - moc
---

# pyrlyn/tools documentation

Map of the notes in this vault. The repository root is the vault; notes live in `docs/`.

## Start here

- [[Overview]]: what the repository is, who uses it and what exists today.
- [[Architecture]]: how the `ptools` command is put together and how it talks to the tools it wraps.
- [[Modules]]: every directory and file, with its role and entry points.
- [[remaining-work|Remaining work]]: what is left to do, in priority order.

## Guides

- [[Usage]]: the `ptools` subcommands, flags, environment variables and exit codes.
- [[consuming|Consuming pyrlyn/tools]]: how another repository pins `ptools` in `mise.toml` and
  calls it from a justfile; how this repository is released.
- [[Build]]: toolchain, type check, tests and what CI runs.

## Research: cargo-target-slim

Measurements of Cargo `target/` growth and of ways to limit it. The code and data are in
[cargo-target-slim/](../cargo-target-slim).

- [[cargo-target-slim/README|cargo-target-slim README]]: what the harness measures and how to
  rerun it.
- [[REPORT|Cargo target growth measurements]]: the written report of the first rounds.
- [[RESULTS]]: tables for every variant of the edit-revert benchmark.
- [[cargo-slim-research-results|cargo-slim research results]]: short summary of the outcome.
- [[cargo-target-slim/rustc-slim/README|rustc-slim README]]: the `rustc` wrapper prototype.

## Repository files

- [README.md](../README.md)
- [AGENTS.md](../AGENTS.md)
- [CONTRIBUTING.md](../CONTRIBUTING.md)
- [LICENSE](../LICENSE)

## Review notes

- [[2026-12-27-review-notes]]: findings of the Dec 27 review that are not bugs
