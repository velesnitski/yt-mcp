# 079 — Container logs go to the process streams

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

- `YOUTRACK_LOG_FILE=-` and `YOUTRACK_ANALYTICS_FILE=-` write that log to
  the process stream instead of a file.
  - The stream is stdout on the HTTP transports and stderr on stdio and in
    headless mode. `main()` passes it to `build_server(log_stream=…)`.
  - With `-`, the stream handler is the only handler of the error log, so
    nothing is written twice to the same collector.
  - Analytics lines on a stream carry `"log": "analytics"` so they can be
    told apart from the error log. File lines are unchanged.
- The Dockerfile sets both variables to `-`.
- Outside a container nothing changes: the files stay the default.
- The `yt_mcp` logger no longer propagates. `FastMCP()` calls
  `logging.basicConfig`, an INFO stderr handler on the root logger, which
  wrote every server line a second time as plain text and let INFO through
  to headless stderr. stdout on stdio is not touched either way.

## Consequences

- `docker logs` shows the server log and every tool call. On HTTP they go
  to stdout, next to uvicorn's access log; uvicorn's startup lines stay on
  stderr, as uvicorn writes them.
- Analytics carries query text, keywords and people, as the file did. It
  now reaches whatever log driver the container uses.
- `~/.yt-mcp/` in the container holds no logs: only `instance_id`, deadline
  configs and snapshots.
  - `docker-compose.yml` bind-mounts it from `./yt-mcp-data`, with all
    the mount needs:
    - the host user (`YT_MCP_UID`/`YT_MCP_GID`), since a bind mount keeps
      host ownership;
    - `HOME=/home/mcp`, since a uid without a passwd entry gets `HOME=/`;
    - an empty tmpfs at `/home/mcp` (mode 755), since images before
      1.43.0 keep it at 700 for uid 1000 and another uid could not reach
      the mount.

    The published image (2026-04, arm64 only) is one of those older images.
  - The image pre-creates the directory and makes `/home/mcp` traversable,
    for `docker run --user` without compose.
  - Without a mount, the ID changes on every new container.
- Tests in `tests/test_log_streams.py`:
  - `-` adds no file handler, and a single stream handler.
  - A real HTTP server logs to stdout and creates no files.
  - A real stdio server keeps stdout pure JSON-RPC and logs to stderr.
