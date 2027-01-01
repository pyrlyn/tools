---
title: Remaining work
tags:
  - tools
  - reference
---

# Remaining work

As of 2026-12-31, the `ptools` commands work and the Cargo `target/` research is finished. The `ci` workflow is
switched off, and the repository has no release tag yet. See [[Overview]] for what exists.

## P1: next

- [ ] **Switch CI back on.** The type check, the tests and the generated-file check do not run on pull requests. Done
  when the `ci` workflow is enabled and passes on `main`.
  Source: [ci.yml](../.github/workflows/ci.yml),
  [runs of the workflow](https://github.com/pyrlyn/tools/actions/workflows/ci.yml).
- [ ] **Publish the `v0.1.0` tag.** The instructions pin it, but it does not exist, so the documented install fails.
  Done when the tag is on `main` and an install from it works. Depends on a green CI run.
  Source: [README.md](../README.md), [[consuming|Consuming pyrlyn/tools]].

## P3: polish

- [ ] **Fix the points of the December review.** The merge script should merge only the commit that was confirmed, and
  `ptools swarfr` should refuse unknown options. Done when the four points are fixed with tests.
  Source: [[2026-12-27-review-notes|review notes]].

## In progress

- [#37](https://github.com/pyrlyn/tools/pull/37): an automatic backup of a SonarCloud setup; to be finished or closed.
- [#38](https://github.com/pyrlyn/tools/pull/38): an automatic backup of the Cargo research; the content is already on
  `main`.
