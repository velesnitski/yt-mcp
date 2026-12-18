# 079 — Host allowlist and lean error reports

Contributed in PR #7, taken in as a focused subset.

## Context

- **Host check in containers.** Since ADR-074 the HTTP transports accept
  any `Host` header when bound to an address other than localhost, such as
  `0.0.0.0` in a container. A container published on localhost then has no
  DNS-rebinding protection: a web page in the user's browser can reach it
  through a domain that resolves to 127.0.0.1.
- **Error reports carried more than needed.** By default the Sentry SDK
  sends frame locals, request bodies, the host name and log breadcrumbs.
  The configuration object rendered its credential in its repr, and tool
  breadcrumbs carried argument values (queries, keys, people).
- **Two small papercuts.** Every server log line was written twice: the
  framework installs a root handler and our logger propagated to it. A
  misspelt name in `DISABLED_TOOLS` left the tool enabled without notice.

## Decision

- **`YT_MCP_ALLOWED_HOSTS`.** When set, the HTTP transports accept only the
  listed `Host` and `Origin` values, on any bind address. With OAuth on,
  the public OAuth host is added. When unset, the ADR-074 rule stays, and a
  non-local bind logs a warning.
- **Error reports carry the stack and the error type.**
  - No frame locals, no request bodies, a fixed server name.
  - Log-record breadcrumbs are dropped; HTTP breadcrumbs keep method, path
    and status.
  - URL queries are stripped from messages, exceptions and request URLs.
  - Tool breadcrumbs list argument names, not values.
  - The configuration's credential is excluded from its repr.
- **Logs once.** The `yt_mcp` logger no longer propagates.
- **Unknown `DISABLED_TOOLS` names** are logged as a warning at startup.

Not taken here: log streams for containers, the image rebuild and the
Compose changes. They are separate topics.

## Consequences

- A container can keep DNS-rebinding protection with one variable.
- Error reports stay useful for debugging and say nothing about the
  tracker's content. The local log and analytics files keep the detail.
- Tests: `tests/test_sentry_privacy.py`, `tests/test_sentry_init.py`,
  `tests/test_http_transports.py` and `tests/test_registration.py`. Each
  rule was checked against a mutant of the code it guards.
