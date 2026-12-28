# syntax=docker/dockerfile:1

# Base images are pinned by tag AND digest (ADR-082): the tag says what it
# is, the digest makes every build use the same bytes. Bump both together:
#   docker buildx imagetools inspect python:<ver>-slim-trixie
ARG PYTHON_IMAGE=python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS builder

COPY --from=uv /uv /usr/local/bin/uv

# Install exactly what uv.lock pins (--frozen: never re-resolve), into a
# venv that the runtime stage copies whole.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

# Dependencies first: this layer is reused until uv.lock changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY README.md ./
COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

FROM ${PYTHON_IMAGE}

# Debian security fixes released after the base image was built; the
# digest pins Python, not the OS patch level. The server never installs
# packages at run time, so the base image's pip is only attack surface.
RUN apt-get update \
    && apt-get upgrade --yes --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && pip uninstall --yes --root-user-action=ignore pip \
    && groupadd --gid 1000 mcp \
    && useradd --uid 1000 --gid mcp --shell /bin/sh --create-home mcp

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

USER mcp
EXPOSE 8000

# Logs go to the container's streams, not to files inside it (ADR-081):
# stdout on the HTTP transports, stderr on stdio, where stdout is MCP.
ENV PYTHONUNBUFFERED=1 \
    YOUTRACK_LOG_FILE=- \
    YOUTRACK_ANALYTICS_FILE=-

# Probes the socket, not a path: /sse exists only on the SSE transport.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import socket; socket.create_connection(('127.0.0.1', 8000), 3).close()" || exit 1

ENTRYPOINT ["yt-mcp"]
CMD ["--transport", "sse", "--port", "8000"]
