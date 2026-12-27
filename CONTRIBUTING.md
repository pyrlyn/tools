# Contributing

Follow the organization rules in [pyrlyn/.github](https://github.com/pyrlyn/.github): English
everywhere, Conventional Commits, one pull request per change, squash merge, no direct pushes
to `main`.

- `mise install` installs the pinned Python and uv; `just check` is the gate (`mypy --strict`,
  pytest). All code is strictly typed (`from __future__ import annotations`, full annotations).
- A new tool belongs here only when at least two repositories carry the same code today, or a
  second repository is moved onto it in the same series of pull requests.
- Tools take no runtime dependencies unless they earn it: consumers install them from source
  with uv.
- The workflows in `.github/workflows` are generated from `ci/cue` with the shared parts of pyrlyn/ci
  (`bash ci/cue/gen.sh`). CI starts once per pull request, when it is opened or marked ready for
  review; a `/ci` comment runs it again.
