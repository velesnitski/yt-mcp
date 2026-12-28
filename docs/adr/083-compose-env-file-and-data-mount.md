# 083 — Compose: settings from `.env`, data on the host, localhost only

Follow-up to PR #7; ADR-079 left this topic for a separate change.

## Context

- **The token was written into `docker-compose.yml`**, a tracked file.
- **The server's data was lost with the container.** `~/.yt-mcp` holds the
  instance id, deadline configs, the deadline audit log and snapshots.
- **The port was published on every interface.** The HTTP transports have
  no authentication unless OAuth is configured, so anyone who reached the
  port acted with the token. The `Host` check was off as well (ADR-079).

## Decision

- **`YOUTRACK_URL` and `YOUTRACK_TOKEN` come from `.env`** (git-ignored;
  `.env.example` is the template). Local changes go into
  `docker-compose.override.yml`, git-ignored too.
- **`./yt-mcp-data` is mounted as `~/.yt-mcp`.** A bind mount keeps host
  ownership, so it needs:
  - `user:` from `YT_MCP_UID` / `YT_MCP_GID` (default 1000);
  - `HOME=/home/mcp`, since a uid without a passwd entry gets `HOME=/`;
  - a tmpfs at `/home/mcp` with mode 755. The image keeps that directory at
    700 for uid 1000, so another uid could not reach the mount. Nothing
    else the server needs lives there.
- **`yt-mcp-data/` is checked in empty.** Docker would create a missing
  directory as root.
- **Localhost only by default:** the port is published on `127.0.0.1`, and
  `YT_MCP_ALLOWED_HOSTS` lists the localhost names. `.env` can override the
  list.

## Consequences

- **Existing Compose users must create `.env`.** Those who serve other
  machines must also change `ports:` and set `YT_MCP_ALLOWED_HOSTS`. A
  client on the Compose network needs `youtrack-mcp:*` in that list.
- The data survives container rebuilds and is readable on the host.
- It needs an image built from 1.45.0 or later: the one on Docker Hub
  (1.7.0) does not start on the HTTP transports (fixed in ADR-074) and
  does not know `YT_MCP_ALLOWED_HOSTS`.
