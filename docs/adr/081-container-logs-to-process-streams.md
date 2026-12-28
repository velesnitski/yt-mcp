# 081 — Container logs go to the process streams

Follow-up to PR #7; ADR-079 left this topic for a separate change.

## Context

Inside the image, the server wrote `~/.yt-mcp/yt-mcp.log` and
`~/.yt-mcp/analytics.log` in the container's own filesystem.

- The error log was also copied to stderr, so `docker logs` saw it. The
  file was a second copy that no one read, and it was lost with the
  container.
- The analytics log (one line per tool call) went only to its file. Outside
  the container it could not be seen at all.

A container's log collector reads stdout and stderr. stdout is not free in
every mode, though:

- On the stdio transport (`docker run -i … --transport stdio`) it carries
  MCP JSON-RPC.
- In headless mode (`yt-mcp run`) it carries the result.

A log line there breaks the client.

## Decision

- **`YOUTRACK_LOG_FILE=-` and `YOUTRACK_ANALYTICS_FILE=-`** write that log
  to the process stream instead of a file.
  - The stream is stdout on the HTTP transports and stderr on stdio and in
    headless mode. `main()` passes it to `build_server(log_stream=…)`.
  - With `-`, the stream handler is the only handler of the error log, so
    nothing is written twice to the same collector.
  - Analytics lines on a stream carry `"log": "analytics"`, so they can be
    told apart from the error log. File lines are unchanged.
- **The Dockerfile sets both variables to `-`.**
- Outside a container nothing changes: the files stay the default.

## Consequences

- `docker logs` shows the server log and every tool call. On HTTP they go
  to stdout, next to uvicorn's access log; uvicorn's startup lines stay on
  stderr, as uvicorn writes them.
- Analytics carries query text, keywords and people, as the file did. It
  now reaches whatever log driver the container uses. Set
  `YOUTRACK_ANALYTICS_FILE` to a path to keep it in a file.
- Tests in `tests/test_log_streams.py`:
  - `-` adds no file handler, and a single stream handler.
  - A real HTTP server logs to stdout and creates no files.
  - A real stdio server keeps stdout pure JSON-RPC and logs to stderr.
  - Headless keeps stdout for the result.
