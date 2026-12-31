---
title: Review notes (Dec 27)
tags:
  - tools
  - research
---

# Review notes (Dec 27)

Findings of the Dec 27 review. No bugs were found that need a code change.

## `--match-head-commit` does not protect anything in `tools/list.py`

`merge_pr()` reads the head SHA again right before merging and passes it to
`gh pr merge --match-head-commit`. A push that landed after the list was shown and confirmed is
therefore merged as well. `open_prs()` already asks for `headRefOid` but never uses it.
Suggestion: pass the SHA from the listing, so a pull request that changed after the confirmation
is reported instead of merged.

Fixed: the listing that was confirmed is merged, with its commits.

## `tests/test_cli.py` needs the package importable

The tests run `python -m ptools` in a subprocess with `cwd` set to a temporary directory. They
pass when `ptools` is installed (as `just check` does through uv) or `PYTHONPATH` is absolute;
with `PYTHONPATH=src`, 14 of them fail with "No module named ptools". Suggestion: set
`PYTHONPATH` to the absolute `src` path inside the `ptools()` helper.

Fixed as suggested; pytest finds `src` through `pyproject.toml`.

## `ptools swarfr` accepts anything as a directory

`swarfr()` takes the first argument as the target directory and ignores the rest. An option such
as `--help` or a typo is treated as a missing directory, and the command exits 0 without a word.
`sweep` already rejects unknown options; `swarfr` could do the same.

Fixed: options, extra arguments and a missing named directory end with exit code 2.

## `on_path` does not check the executable bit

`on_path()` accepts any regular file of that name, so a non-executable file earlier on `PATH`
makes `run()` fail with "permission denied" instead of the "not found" message. Suggestion:
`shutil.which`.

Fixed as suggested.
