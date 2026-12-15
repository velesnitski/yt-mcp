# 078 — Host checks in containers, nothing personal in Sentry, a locked image

## Context

A security review found three problems.

- **DNS rebinding in containers.** The SDK checks the `Host` header only
  when the server is built for localhost. A container binds `0.0.0.0`, so
  `http_app` turned the check off (ADR-074). A web page open in the user's
  browser could then point a domain at `127.0.0.1` and call every tool,
  writes included, with the configured token. Publishing the port on
  `127.0.0.1` does not help: the browser itself is on localhost. Verified
  live: `Host: attacker.example` got 200 from the container and 421 from a
  localhost bind.
- **Sentry received the token and YouTrack content** when `SENTRY_DSN` was
  set.
  - `YouTrackConfig`'s repr included the token, and the SDK sends frame
    locals by default (`include_local_variables=True`). It serializes
    objects by repr and scrubs only by key name.
  - Tool breadcrumbs carried parameter values (queries, keywords, people)
    and error text.
  - httpx logs every request URL at INFO, which became a log breadcrumb.
    The HTTP integration's breadcrumbs carried the query too.
  - Exception messages embed the request URL.
  - In HTTP mode the request body (tool arguments) went with an event.
  - `_scrub_event` only touched `event["extra"]`.
- **The image ignored `uv.lock`.** `pip install .` resolved from the
  `pyproject.toml` ranges at build time: 21 packages differed from the
  audited lock. The base image was unpinned, and the bundled pip carried
  six CVEs of its own.

## Decision

- **`YT_MCP_ALLOWED_HOSTS`** (comma-separated `host`, `host:port`,
  `host:*`). When it is set, the HTTP transports accept exactly those
  `Host` headers, on any bind address. Origins are the same hosts over
  `http` and `https`. With OAuth, the public OAuth host is added.
  - Unset, bound to localhost: the SDK's own list, as before.
  - Unset, bound elsewhere: no check, as before (clients reach the server
    by names it cannot guess), now with a startup warning.
  - The README's `docker run` example sets the localhost names.
- **Sentry sends stack and error type, not content:**
  - `include_local_variables=False`, `max_request_body_size="never"`,
    `server_name="yt-mcp"`.
  - Log-record breadcrumbs are dropped. HTTP breadcrumbs lose their query.
    Tool breadcrumbs carry parameter names only, and no error text.
  - URL queries are filtered from exception values, log messages and the
    request URL. Request data is dropped.
  - `YouTrackConfig.token` has `repr=False`.
  - The ADR-076 retry drops only `send_default_pii`. An SDK that rejects a
    privacy option fails again, and Sentry stays off.
- **The image is built with uv from `uv.lock`** (`uv sync --frozen`).
  - Python and uv images are pinned by tag and digest
    (python 3.15.2-slim-trixie, uv 0.13.12).
  - The runtime stage applies Debian security updates and removes pip.
  - Dependency floors in `pyproject.toml` are raised to the locked versions,
    since `uvx --from git+…` resolves from the ranges, not the lock.

## Consequences

- A browser can no longer drive a container started with
  `YT_MCP_ALLOWED_HOSTS` set. A container started without it
  behaves as before and says so in its log.
- Sentry reports are less detailed. The local log and analytics files keep
  the full text.
- Image builds are reproducible for Python packages. Debian patch level
  still follows the archive at build time, by design.
- trivy 0.77.0 on the new image: 0 Python findings, 0 fixable HIGH or
  CRITICAL. 53 HIGH remain in Debian packages with no fix released.
- Tests:
  - `tests/test_http_transports.py`: a `0.0.0.0` bind with allowed hosts
    refuses a foreign `Host` (421) or `Origin` (403), on both transports.
  - `tests/test_sentry_privacy.py` and `tests/test_sentry_init.py`: the
    scrubbers and the init options.
