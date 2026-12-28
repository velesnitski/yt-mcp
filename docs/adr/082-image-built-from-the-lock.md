# 082 — The image is built from `uv.lock`

Follow-up to PR #7; ADR-079 left this topic for a separate change.

## Context

- **The image ignored `uv.lock`.** `pip install .` resolved from the
  `pyproject.toml` ranges at build time, so the image held versions that
  neither the lock nor the test suite had seen. On 2026-12-28, 23 of its
  packages differed from the lock, some by a major version.
- **The base image was not pinned.** `python:3.12-slim` is a moving tag:
  two builds of one commit could differ.
- **pip shipped in the runtime image**, where nothing uses it. It carried
  six known CVEs of its own.

## Decision

- **Dependencies come from the lock:** `uv sync --frozen` into `/opt/venv`,
  which the runtime stage copies whole. Dependencies are a separate layer,
  reused until `uv.lock` changes.
- **Base images are pinned by tag and digest** (python 3.12.16-slim-trixie,
  uv 0.13.12). Both digests are multi-platform indexes that include
  `linux/amd64` and `linux/arm64`.
- **The runtime stage applies Debian updates and removes pip.** The digest
  pins Python, not the OS patch level.
- **Python stays at 3.12 and `uv.lock` is unchanged.** The lock has no
  Python 3.15 wheels for `cffi`, `pydantic-core` and `rpds-py`, and CI
  tests 3.10 to 3.13. A newer Python and a dependency refresh are separate
  changes.

## Consequences

- Image builds are reproducible for Python and its packages. The Debian
  patch level follows the archive at build time, by design.
- A dependency fix reaches the image only through `uv.lock`: refresh the
  lock (`uv lock --upgrade`) before a release that needs it. Base images
  need a manual bump too.
- The build needs BuildKit (`RUN --mount`), the default since Docker 23.
- trivy 0.77.0: no findings in Python packages (the previous image: 6, all
  in pip). Debian findings are the same in both, none with a fix released.
