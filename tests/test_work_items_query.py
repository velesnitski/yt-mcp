"""get_work_items by query, and argument-validation errors kept out of
Sentry (ADR-078). Invented data only."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from yt_mcp.errors import UserInputError
from yt_mcp.logging import _is_user_input_error, _scrub_event
from yt_mcp.tools import history


def _wi(iid, minutes, name):
    return {"issue": {"idReadable": iid}, "duration": {"minutes": minutes},
            "author": {"login": name.lower(), "name": name}, "date": 0}


def _tool(items):
    tools = {}
    mcp = MagicMock()
    mcp.tool.return_value = lambda f: tools.setdefault(f.__name__, f)
    client = MagicMock()
    client.get = AsyncMock(return_value=items)
    resolver = MagicMock()
    resolver.resolve.return_value = client
    history.register(mcp, resolver)
    return tools["get_work_items"], client


def test_query_mode_totals_per_issue_largest_first():
    fn, client = _tool([_wi("PROJ-4201", 30, "Ann"), _wi("PROJ-4202", 90, "Bob"),
                        _wi("PROJ-4201", 45, "Bob")])
    out = asyncio.run(fn(query="project: PROJ", since="2026-03-02"))
    path, params = client.get.call_args.args[0], client.get.call_args.kwargs["params"]
    assert path == "/api/workItems"
    assert params["query"] == "project: PROJ" and params["startDate"] == "2026-03-02"
    assert "endDate" not in params
    lines = [l for l in out.splitlines() if l.startswith("- ")]
    assert lines[0] == "- **PROJ-4202**: 1h 30m (1 entry, by Bob)"
    assert lines[1] == "- **PROJ-4201**: 1h 15m (2 entries, by Ann, Bob)"
    assert "**Total:** 2h 45m across 2 issues" in out


def test_query_mode_empty():
    fn, _ = _tool([])
    out = asyncio.run(fn(query="project: PROJ", until="2026-03-31"))
    assert out.startswith("No work items found for `project: PROJ` in … → 2026-03-31")


@pytest.mark.parametrize("kwargs", [{}, {"issue_id": "PROJ-1", "query": "project: PROJ"}])
def test_exactly_one_of_issue_or_query(kwargs):
    fn, client = _tool([])
    with pytest.raises(UserInputError):
        asyncio.run(fn(**kwargs))
    client.get.assert_not_called()


def test_query_mode_rejects_bad_date():
    fn, client = _tool([])
    with pytest.raises(UserInputError):
        asyncio.run(fn(query="project: PROJ", since="29.07.2026"))
    client.get.assert_not_called()


def test_issue_mode_unchanged():
    fn, client = _tool([{"id": "1-1", "date": 0, "duration": {"minutes": 75},
                         "author": {"name": "Ann"}}])
    out = asyncio.run(fn(issue_id="PROJ-4203"))
    assert client.get.call_args.args[0] == "/api/issues/PROJ-4203/timeTracking/workItems"
    assert "**1h 15m** by Ann" in out and "**Total:** 1h 15m" in out


# --- Sentry: framework argument validation is caller input -----------------

_MSG = ("Error executing tool get_work_items: 1 validation error for "
        "get_work_itemsArguments\nissue_id\n  Field required [type=missing]")


def _framework_error():
    try:
        try:
            raise ValueError(_MSG.split(": ", 1)[1])
        except ValueError as inner:
            raise RuntimeError(_MSG) from inner
    except RuntimeError as outer:
        return outer


def test_argument_validation_error_is_user_input():
    assert _is_user_input_error(_framework_error())


def test_argument_validation_event_dropped_with_and_without_exc_info():
    exc = _framework_error()
    assert _scrub_event({}, {"exc_info": (type(exc), exc, None)}) is None
    assert _scrub_event({"logentry": {"formatted": _MSG}}, {}) is None


def test_other_errors_still_reported():
    exc = RuntimeError("1 validation error for SomeModel")
    assert not _is_user_input_error(exc)
    assert _scrub_event({"logentry": {"formatted": str(exc)}}, {}) is not None
