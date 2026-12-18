---
title: Build and test
tags:
  - tools
  - guide
---

# Build and test

## Toolchain

[mise.toml](../mise.toml) pins the tools (mise 2026.11.14 or newer):

| Tool | Version |
| --- | --- |
| Python | 3.15.2 |
| uv | 0.13.13 |
| just | 1.59.0 |

`mise install` installs them. The package itself supports Python 3.11 or newer
(`requires-python` in [pyproject.toml](../pyproject.toml)), and mypy checks against 3.11.

Development dependencies are the `dev` group in `pyproject.toml`: mypy and pytest. uv resolves
them from `uv.lock`.

## Commands

The [justfile](../justfile) has three recipes. They run uv through `mise exec -- uv`; set the
`UV` environment variable to override that when mise is already activated.

| Command | What it runs |
| --- | --- |
| `just typecheck` | `uv run --group dev mypy`: `mypy --strict` over `src` and `tests`. |
| `just test` | `uv run --group dev pytest`: the suite in `tests`. |
| `just check` | Both. This is the default recipe and the gate every change must pass. |

There is no separate lint or format recipe.

To run the tool from a checkout: `uv run ptools --help`, or `python -m ptools --help` with
`src` on `PYTHONPATH`.

## Typing rules

The mypy configuration is in `pyproject.toml`: `strict = true`, `warn_unreachable = true`,
files `src` and `tests`. Every module starts with `from __future__ import annotations` and every
function is fully annotated. `tools/list.py` is outside this check.

## Tests

The tests are described in [[Modules#tests]]. They need a Unix `sh` and are skipped on Windows.

## Continuous integration

[.github/workflows/ci.yml](../.github/workflows/ci.yml) runs on pushes to `main`, on pull
requests and on manual dispatch. One job, on `ubuntu-latest` and `macos-latest`, checks out the
repository, installs the pinned tools with `jdx/mise-action` and runs `mise exec -- just check`.

Renovate updates the pinned versions; [renovate.json](../renovate.json) extends the
configuration in pyrlyn/.github.

## cargo-target-slim

`just check` and CI do not build or run anything under `cargo-target-slim/`. Its scripts and
crates are run by hand; see the [[cargo-target-slim/README|cargo-target-slim README]] and the
[[cargo-target-slim/rustc-slim/README|rustc-slim README]].

## Releases

A release is a `vX.Y.Z` tag on `main`. Nothing is published to PyPI or crates.io. See
[[consuming#Releasing this repository]].
