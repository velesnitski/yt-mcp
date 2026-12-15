"""YOUTRACK_LOG_FILE / YOUTRACK_ANALYTICS_FILE = "-": logs go to the process
streams, never to files — stdout on HTTP, stderr where stdout is the protocol
(ADR-079)."""

import io
import json
import logging
import logging.handlers
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

from yt_mcp import logging as ytlog


@pytest.fixture
def clean_loggers():
    """setup_logging adds handlers to process-wide loggers, and earlier tests
    leave theirs: start each test empty, restore afterwards."""
    names = ("yt_mcp", "yt_mcp.analytics")
    saved = {n: list(logging.getLogger(n).handlers) for n in names}
    saved_analytics = ytlog._analytics_logger
    for n in names:
        logging.getLogger(n).handlers[:] = []
    yield
    for n in names:
        logging.getLogger(n).handlers[:] = saved[n]
    ytlog._analytics_logger = saved_analytics


def _file_handlers(name):
    return [h for h in logging.getLogger(name).handlers
            if isinstance(h, logging.FileHandler)]


async def test_dash_sends_both_logs_to_the_stream(monkeypatch, tmp_path, clean_loggers):
    monkeypatch.setenv("YOUTRACK_LOG_FILE", "-")
    monkeypatch.setenv("YOUTRACK_ANALYTICS_FILE", "-")
    monkeypatch.chdir(tmp_path)  # a stray relative file "-" would land here
    stream = io.StringIO()
    logger = ytlog.setup_logging(log_stream=stream)
    assert not _file_handlers("yt_mcp")
    assert not _file_handlers("yt_mcp.analytics")

    logger.info("hello from the server")

    @ytlog.logged
    async def search_issues(query=""):
        return "ok"

    await search_issues(query="project: PROJ")

    lines = [json.loads(l) for l in stream.getvalue().splitlines()]
    assert any(l.get("msg") == "hello from the server" for l in lines)
    (analytics,) = [l for l in lines if l.get("log") == "analytics"]
    assert analytics["tool"] == "search_issues"
    assert analytics["params"] == {"query": "project: PROJ"}
    assert list(tmp_path.iterdir()) == []


def test_dash_writes_the_server_log_once(monkeypatch, clean_loggers):
    """With "-" the stream handler IS the log; the always-on stderr handler
    must not add a second copy to the same collector."""
    monkeypatch.setenv("YOUTRACK_LOG_FILE", "-")
    monkeypatch.setenv("YOUTRACK_ANALYTICS_FILE", "-")
    stream = io.StringIO()
    before = list(logging.getLogger("yt_mcp").handlers)
    logger = ytlog.setup_logging(log_stream=stream)
    added = [h for h in logger.handlers if h not in before]
    assert len(added) == 1
    assert added[0].stream is stream


def test_files_stay_the_default(monkeypatch, tmp_path, clean_loggers):
    monkeypatch.setenv("YOUTRACK_LOG_FILE", str(tmp_path / "err.log"))
    monkeypatch.setenv("YOUTRACK_ANALYTICS_FILE", str(tmp_path / "an.log"))
    ytlog.setup_logging(log_stream=io.StringIO())
    assert _file_handlers("yt_mcp")
    assert _file_handlers("yt_mcp.analytics")


def test_server_log_does_not_reach_the_root_logger(monkeypatch, clean_loggers):
    """FastMCP() calls logging.basicConfig: a root handler on stderr. Our
    records must not reach it, or every line is written twice."""
    monkeypatch.setenv("YOUTRACK_LOG_FILE", "-")
    monkeypatch.setenv("YOUTRACK_ANALYTICS_FILE", "-")
    root_stream = io.StringIO()
    root_handler = logging.StreamHandler(root_stream)
    logging.getLogger().addHandler(root_handler)
    try:
        stream = io.StringIO()
        ytlog.setup_logging(log_stream=stream)
        logging.getLogger("yt_mcp.client").warning("only once")
    finally:
        logging.getLogger().removeHandler(root_handler)
    assert stream.getvalue().count("only once") == 1
    assert root_stream.getvalue() == ""


def test_analytics_file_lines_are_not_tagged():
    record = logging.LogRecord("yt_mcp.analytics", logging.INFO, "", 0, "t", (), None)
    assert "log" not in json.loads(ytlog.AnalyticsFormatter().format(record))


# --- the real entry point, as a container runs it ---------------------------

def _env(tmp_path):
    env = dict(os.environ)
    env.update({
        "YOUTRACK_URL": "https://test.youtrack.cloud", "YOUTRACK_TOKEN": "perm:test",
        "YOUTRACK_LOG_FILE": "-", "YOUTRACK_ANALYTICS_FILE": "-",
        "SENTRY_DSN": "", "YT_MCP_ALLOWED_HOSTS": "", "HOME": str(tmp_path),
        # Logged by register_all, after FastMCP() has set up the root logger:
        # shows whether a line written then comes out once.
        "DISABLED_TOOLS": "no_such_tool",
    })
    return env


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_LATE_LINE = b"unknown tool name(s) no_such_tool"


def test_http_transport_logs_to_stdout(tmp_path):
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "yt_mcp.server", "--transport", "streamable-http",
         "--host", "127.0.0.1", "--port", str(port)],
        env=_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                httpx.get(f"http://127.0.0.1:{port}/mcp", timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.1)
    finally:
        proc.terminate()
        out, err = proc.communicate(timeout=10)
    assert b"Starting yt-mcp" in out
    assert b"Starting yt-mcp" not in err
    assert out.count(_LATE_LINE) == 1
    assert _LATE_LINE not in err
    assert not (tmp_path / ".yt-mcp" / "yt-mcp.log").exists()
    assert not (tmp_path / ".yt-mcp" / "analytics.log").exists()


def test_stdio_keeps_stdout_for_the_protocol(tmp_path):
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "0"}}}
    proc = subprocess.Popen(
        [sys.executable, "-m", "yt_mcp.server", "--transport", "stdio"],
        env=_env(tmp_path), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        proc.stdin.write((json.dumps(init) + "\n").encode())
        proc.stdin.flush()
        first = proc.stdout.readline()
    finally:
        proc.kill()
        rest, err = proc.communicate(timeout=10)
    assert json.loads(first)["id"] == 1  # nothing but JSON-RPC on stdout
    for line in rest.splitlines():
        json.loads(line)
    assert b"Starting yt-mcp" in err
    assert err.count(_LATE_LINE) == 1


def test_headless_stderr_has_each_line_once(tmp_path):
    """Headless keeps stderr to warnings; the root handler printed INFO too."""
    proc = subprocess.run(
        [sys.executable, "-m", "yt_mcp.server", "tools"],
        env=_env(tmp_path), capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.count(_LATE_LINE) == 1
    assert b"Starting yt-mcp" not in proc.stderr  # INFO, below WARNING
    assert b"search_issues" in proc.stdout
