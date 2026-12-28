# 084 — A normal streamable HTTP disconnect is not an error

Contributed in PR #13; fixes issue #12.

## Context

With `mcp` 1.30 and `anyio` 4.16, every client that disconnects from the
streamable HTTP transport leaves an "Error in standalone SSE writer"
traceback in the log. The SDK logs it at ERROR, so with `SENTRY_DSN` set
each disconnect is also an event. The cause is `anyio.ClosedResourceError`
from a stream that session teardown closed: an expected end, not a fault.
Requests are not affected. `uv.lock` holds `anyio` at 4.15.1, so only
fresh `pip` / `uvx` installs see it.

## Decision

A filter on the `mcp.server.streamable_http` logger drops exactly that
record: that logger name, that message, and a `ClosedResourceError`.
Every other record passes, including the same message with another
exception or with none. The filter sits on the logger, so the record
never reaches the root handlers or Sentry's logging integration.

## Consequences

- Normal disconnects leave no traceback and no Sentry event.
- A real fault in the SSE writer still logs and reports.
- The filter matches the SDK's own message text; if a later `mcp` release
  changes it, the tracebacks return and the test pins the old text.
- Tests: `TestNormalStreamableDisconnectFilter` in
  `tests/test_logging_and_server.py`.
