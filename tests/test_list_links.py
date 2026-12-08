"""Linked issues in issue lists (ADR-077). Invented data only."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import yt_mcp.formatters as _fmt
from yt_mcp.formatters import LIST_FIELDS, LIST_LINKS_MAX, format_issue_list, link_tokens


def _state_cf(name):
    # YouTrack ignores state(name) on linked issues; the state comes back as
    # a custom field (contract.linked_state).
    return {"customFields": [{"name": "State", "value": {"name": name}}]}


def _link(type_name, direction, *issues):
    return {"linkType": {"name": type_name}, "direction": direction, "issues": list(issues)}


def _issue(iid, links=None):
    return {"idReadable": iid, "summary": "Invented summary", "state": {"name": "Open"},
            "assignee": {"name": "Dev"}, "customFields": [], "links": links}


PARENT = _issue("PROJ-4101", [
    _link("Depend", "OUTWARD", {"idReadable": "PROJ-4102", **_state_cf("In Progress")}),
    _link("Subtask", "INWARD", {"idReadable": "PROJ-4103", **_state_cf("Done")}),
])


@pytest.fixture(params=[False, True], ids=["report", "compact"])
def mode(request, monkeypatch):
    monkeypatch.setattr(_fmt, "COMPACT", request.param)


def test_list_shows_linked_issues_with_state(mode):
    out = format_issue_list([PARENT])
    assert "↳ links: Depend(OUTWARD):PROJ-4102[In Progress], Subtask(INWARD):PROJ-4103[Done]" in out


def test_list_without_links_adds_no_line(mode):
    for links in (None, [], [_link("Depend", "OUTWARD")]):
        out = format_issue_list([_issue("PROJ-4104", links)])
        assert "↳" not in out
        assert len(out.splitlines()) == 1


def test_list_caps_links_and_counts_the_rest(mode):
    many = [{"idReadable": f"PROJ-{4110 + i}"} for i in range(LIST_LINKS_MAX + 3)]
    out = format_issue_list([_issue("PROJ-4105", [_link("Subtask", "OUTWARD", *many)])])
    line = next(l for l in out.splitlines() if "↳" in l)
    assert line.count("PROJ-41") == LIST_LINKS_MAX
    assert line.endswith(", +3 more")


def test_token_omits_empty_state():
    assert link_tokens([_link("Relates", "BOTH", {"idReadable": "PROJ-4106"})]) == [
        "Relates(BOTH):PROJ-4106"]


def test_null_link_parts_do_not_crash():
    assert link_tokens([{"linkType": None, "direction": None, "issues": None}, {}]) == []
    assert link_tokens(None) == []


def test_detail_compact_and_list_share_the_token(monkeypatch):
    monkeypatch.setattr(_fmt, "COMPACT", True)
    detail = _fmt.format_issue_detail({**PARENT, "comments": []})
    for token in link_tokens(PARENT["links"]):
        assert token in detail


def test_list_fields_fetch_linked_state_via_custom_fields():
    links = LIST_FIELDS[LIST_FIELDS.index("links("):]
    assert "issues(idReadable" in links and "customFields(name,value(name))" in links


@pytest.mark.parametrize("module,tool,kwargs", [
    ("issues", "search_issues", {"query": "project: PROJ"}),
    ("discovery", "run_saved_search", {"name": "Mine"}),
])
def test_list_tools_request_links(module, tool, kwargs):
    import importlib
    mod = importlib.import_module(f"yt_mcp.tools.{module}")
    tools = {}
    mcp = MagicMock()
    mcp.tool.return_value = lambda f: tools.setdefault(f.__name__, f)
    client = MagicMock()

    async def get(path, params=None):
        if "savedQueries" in path:
            return [{"name": "Mine", "query": "project: PROJ"}]
        return [PARENT]

    client.get = AsyncMock(side_effect=get)
    resolver = MagicMock()
    resolver.resolve.return_value = client
    mod.register(mcp, resolver)
    out = asyncio.run(tools[tool](**kwargs))
    issue_calls = [c for c in client.get.call_args_list if c.args[0] == "/api/issues"]
    assert issue_calls and issue_calls[-1].kwargs["params"]["fields"] == LIST_FIELDS
    assert "PROJ-4102" in out
