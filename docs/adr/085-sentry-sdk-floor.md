# 085 — sentry-sdk floor

## Context

`sentry-sdk` before 2.8.0 passes the parent's environment to a subprocess
even when the caller asks for an empty one (CVE-2024-40647, low). The lock
was already past it, but the declared range `>=2.0,<3` still allowed an
affected version, and an environment that already holds one keeps it.

## Decision

Declare `sentry-sdk>=2.8.0,<3`. The upper bound stays, for ADR-076's reason.
Locked versions do not change. The suite runs against both the lock and the
lowest versions the direct dependencies allow.

The container image needs no change: its Python packages have no known
advisories, and the ones open against its Debian packages have no fixed
version yet. The build already runs `apt-get upgrade` (ADR-082), so a
rebuild without cache picks the fixes up when they are published.
