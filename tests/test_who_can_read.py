"""who_can_read and the `visible to:` hint (ADR-080). Invented data only."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from yt_mcp.contract import READ_ISSUE, ROLE_FIELDS
from yt_mcp.errors import UserInputError, YouTrackPermissionError
from yt_mcp.query_hints import SYNTAX_TIPS, visible_to_note
from yt_mcp.tools.users import read_access

PID = "0-4201"
OPEN = {"idReadable": "PRJA-12", "project": {"id": PID, "shortName": "PRJA"},
        "visibility": {"$type": "UnlimitedVisibility"}}


def _limited(users=(), groups=()):
    return {**OPEN, "visibility": {"$type": "LimitedVisibility",
                                   "permittedUsers": [{"login": u} for u in users],
                                   "permittedGroups": [{"name": g} for g in groups]}}


def _role(holder_type, scope_type="ProjectScope", project=PID, perms=(READ_ISSUE,), name="Developer"):
    scope = {"$type": scope_type, **({"project": {"id": project}} if scope_type == "ProjectScope" else {})}
    return {"role": {"name": name, "permissions": [{"id": p} for p in perms]},
            "holder": {"$type": holder_type, "name": "team-alpha", "login": "dev.a"}, "scope": scope}


@pytest.mark.parametrize("holder, held", [
    ("ProjectTeam", "project team"),   # the documented sample shape
    ("UserGroup", "group team-alpha"),
    ("User", "direct"),
])
def test_role_grants_read(holder, held):
    ans = read_access(OPEN, "dev.a", [_role(holder)])
    assert (ans["readable"], ans["held"], ans["scope"], ans["role"]) == ("yes", held, "project PRJA", "Developer")


def test_role_in_another_project_is_no():
    ans = read_access(OPEN, "dev.a", [_role("User", project="0-4299")])
    assert ans["readable"] == "no" and "no role with Read Issue in PRJA" in ans["why"]


def test_global_role_grants_read_everywhere():
    ans = read_access(OPEN, "dev.a", [_role("UserGroup", scope_type="GlobalScope")])
    assert (ans["readable"], ans["scope"]) == ("yes", "global")


def test_role_without_read_permission_is_skipped():
    ans = read_access(OPEN, "dev.a", [_role("User", perms=("JetBrains.YouTrack.UPDATE_ISSUE",))])
    assert ans["readable"] == "no"


def test_empty_permission_list_trusts_the_query_filter():
    assert read_access(OPEN, "dev.a", [_role("User", perms=())])["readable"] == "yes"


def test_no_roles_is_no():
    assert read_access(OPEN, "dev.a", [])["readable"] == "no"


def test_forbidden_roles_read_is_unknown_never_no():
    ans = read_access(OPEN, "dev.a", None)
    assert ans["readable"] == "unknown" and "Update Project in PRJA" in ans["why"]


def test_limited_issue_user_permitted():
    ans = read_access(_limited(users=["Dev.A"]), "dev.a", [_role("User")])
    assert ans["readable"] == "yes" and ans["limited"] == ["Dev.A"]


def test_limited_issue_user_not_permitted_is_no_even_without_roles():
    for roles in ([_role("User")], None):
        ans = read_access(_limited(users=["dev.b"]), "dev.a", roles)
        assert ans["readable"] == "no" and ans["why"] == "limited to: dev.b"


def test_limited_to_a_group_is_unknown():
    ans = read_access(_limited(groups=["qa"]), "dev.a", [_role("User")])
    assert ans["readable"] == "unknown" and "group qa" in ans["why"]


def _tool(client):
    resolver = MagicMock()
    resolver.resolve.return_value = client
    mcp = MagicMock()
    tools = {}
    mcp.tool.return_value = lambda fn: tools.setdefault(fn.__name__, fn)
    from yt_mcp.tools import users
    users.register(mcp, resolver)
    return tools["who_can_read"]


def _client(roles):
    async def get(path, params=None):
        if path.startswith("/api/issues/"):
            return OPEN
        if path == "/api/users":
            return [{"id": "1-7", "login": "dev.ab"}, {"id": "1-8", "login": "dev.a"}]
        if isinstance(roles, Exception):
            raise roles
        return roles
    c = MagicMock()
    c.get = AsyncMock(side_effect=get)
    return c


def test_tool_queries_roles_by_exact_login_and_project():
    client = _client([_role("ProjectTeam")])
    out = json.loads(asyncio.run(_tool(client)("PRJA-12", "dev.a", format="json")))
    assert out["readable"] == "yes" and out["issue"] == "PRJA-12"
    params = client.get.call_args_list[-1].kwargs["params"]
    assert params["query"] == f"scope:{PID} holder:1-8 permission:{READ_ISSUE}"
    assert params["fields"] == ROLE_FIELDS


def test_tool_reports_403_as_unknown():
    out = asyncio.run(_tool(_client(YouTrackPermissionError("403")))("PRJA-12", "dev.a"))
    assert "readable: **unknown**" in out


def test_tool_rejects_unknown_login():
    with pytest.raises(UserInputError, match="No user with login 'dev.z'"):
        asyncio.run(_tool(_client([]))("PRJA-12", "dev.z"))


def test_visible_to_note_only_on_empty_visible_to_results():
    assert "who_can_read" in visible_to_note("issue id: PRJA-12 visible to: dev.a", 0)
    assert visible_to_note("issue id: PRJA-12 Visible To : dev.a", 0)
    assert visible_to_note("issue id: PRJA-12 visible to: dev.a", 3) == ""
    assert visible_to_note("project: PRJA", 0) == ""


def test_parse_error_hint_names_unknown_ids():
    assert "does not exist" in SYNTAX_TIPS and "Q18" in SYNTAX_TIPS
