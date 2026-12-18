"""What reaches Sentry carries no token and no YouTrack content (ADR-079)."""

import logging
import sys
import types

import pytest

from yt_mcp import logging as ytlog
from yt_mcp.config import YouTrackConfig


def test_config_repr_hides_the_token():
    cfg = YouTrackConfig(url="https://test.youtrack.cloud", token="perm:not-a-real-value")
    assert "perm:not-a-real-value" not in repr(cfg)
    assert "https://test.youtrack.cloud" in repr(cfg)
    assert cfg.token == "perm:not-a-real-value"


@pytest.mark.parametrize("text,expected", [
    ("Server error '500' for url 'https://x.youtrack.cloud/api/issues?query=project:+PROJ+bug'",
     "Server error '500' for url 'https://x.youtrack.cloud/api/issues?[filtered]'"),
    ("GET https://x.youtrack.cloud/api/issues/PROJ-1#frag done",
     "GET https://x.youtrack.cloud/api/issues/PROJ-1?[filtered] done"),
    ("no url here", "no url here"),
    ("https://x.youtrack.cloud/api/issues", "https://x.youtrack.cloud/api/issues"),
])
def test_strip_url_queries(text, expected):
    assert ytlog.strip_url_queries(text) == expected


def test_scrub_event_strips_queries_and_request_data():
    event = {
        "exception": {"values": [{
            "type": "HTTPStatusError",
            "value": "for url 'https://x.youtrack.cloud/api/issues?query=secret+words'",
        }]},
        "logentry": {"message": "GET https://x.youtrack.cloud/api/x?q=1"},
        "request": {
            "url": "http://127.0.0.1:8000/mcp?session=abc",
            "query_string": "session=abc",
            "data": {"params": {"arguments": {"query": "secret words"}}},
        },
    }
    out = ytlog._scrub_event(event, {})
    assert "secret" not in str(out)
    assert "data" not in out["request"]
    assert "query_string" not in out["request"]
    assert out["request"]["url"] == "http://127.0.0.1:8000/mcp?[filtered]"


def test_breadcrumb_from_a_log_record_is_dropped():
    record = logging.LogRecord("httpx", logging.INFO, "", 0,
                               "HTTP Request: GET https://x/api?query=secret", (), None)
    crumb = {"category": "httpx", "message": record.getMessage()}
    assert ytlog._scrub_breadcrumb(crumb, {"log_record": record}) is None


def test_http_breadcrumb_keeps_path_drops_query():
    crumb = {"category": "httplib", "type": "http", "data": {
        "url": "https://x.youtrack.cloud/api/issues?query=secret",
        "method": "GET", "status_code": 200,
        "http.query": "query=secret", "http.fragment": "",
    }}
    out = ytlog._scrub_breadcrumb(crumb, {})
    assert out["data"]["url"] == "https://x.youtrack.cloud/api/issues?[filtered]"
    assert "http.query" not in out["data"]
    assert out["data"]["method"] == "GET" and out["data"]["status_code"] == 200


def test_tool_breadcrumb_carries_param_names_not_values(monkeypatch):
    crumbs = []
    sdk = types.ModuleType("sentry_sdk")
    sdk.add_breadcrumb = lambda **kw: crumbs.append(kw)
    monkeypatch.setitem(sys.modules, "sentry_sdk", sdk)
    monkeypatch.setenv("SENTRY_DSN", "https://key@example.invalid/1")
    ytlog._add_sentry_breadcrumb(
        "search_issues", {"query": "assignee: someone secret", "project": "PROJ"},
        12, "error", 0)
    (crumb,) = crumbs
    assert crumb["data"]["params"] == ["project", "query"]
    assert "secret" not in str(crumb)
    assert "error" not in crumb["data"]
