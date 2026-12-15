# syntax=docker/dockerfile:1

# Base images are pinned by tag AND digest (ADR-078): the tag says what it
# is, the digest makes every build use the same bytes. Bump both together:
#   docker pull python:<ver>-slim-trixie && docker inspect --format '{{index .RepoDigests 0}}' ...
ARG PYTHON_IMAGE=python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS builder

COPY --from=uv /uv /usr/local/bin/uv

# Install exactly what uv.lock pins (--frozen: fail rather than re-resolve),
# into a venv that the runtime stage copies whole.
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
# packages at run time, so the base image's pip is only attack surface
# (and carries its own CVEs).
RUN apt-get update \
    && apt-get upgrade --yes --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && pip uninstall --yes --root-user-action=ignore pip \
    && groupadd --gid 1000 mcp \
    && useradd --uid 1000 --gid mcp --shell /bin/sh --create-home mcp \
    && install -d -o mcp -g mcp /home/mcp/.yt-mcp \
    && chmod 755 /home/mcp
# ^ The data dir exists in the image, and the home is traversable, so a
#   container run as the host user (compose `user:`) reaches a bind mount
#   there; the home holds nothing else.

COPY --from=builder /opt/venv /opt/venv
# Logs go to the container's streams, not to files inside it (ADR-079):
# stdout on the HTTP transports, stderr on stdio, where stdout is MCP.
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    YOUTRACK_LOG_FILE=- \
    YOUTRACK_ANALYTICS_FILE=-

USER mcp
EXPOSE 8000

# Probes the socket, not a path: /sse exists only on the SSE transport.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import socket; socket.create_connection(('127.0.0.1', 8000), 3).close()" || exit 1

ENTRYPOINT ["yt-mcp"]
CMD ["--transport", "sse", "--port", "8000"]
