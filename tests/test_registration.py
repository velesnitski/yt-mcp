import logging
import os
from unittest.mock import patch, AsyncMock, MagicMock

from mcp.server.fastmcp import FastMCP

from yt_mcp.config import YouTrackConfig
from yt_mcp.resolver import InstanceResolver
from yt_mcp.tools import register_all, WRITE_TOOLS
from yt_mcp.tools import DESTRUCTIVE_TOOLS, NON_IDEMPOTENT_TOOLS, _registered_tools


def _make_client():
    """Create a mock YouTrackClient."""
    cfg = YouTrackConfig(url="https://test.youtrack.cloud", token="perm:test")
    mock = MagicMock()
    mock._config = cfg
    mock.base_url = cfg.url  # resolver uses the public property (ADR-024)
    mock.get = AsyncMock(return_value=[])
    mock.post = AsyncMock(return_value={})
    mock.delete = AsyncMock()
    mock.execute_command = AsyncMock()
    mock.update_comment = AsyncMock(return_value={})
    mock.resolve_project_id = AsyncMock(return_value="test-id")
    return mock


def _make_resolver(clients=None):
    """Create a resolver with mock client(s)."""
    if clients is None:
        clients = {"default": _make_client()}
    return InstanceResolver(clients)


def _get_tool_names(mcp: FastMCP) -> set[str]:
    """Extract registered tool names from MCP server."""
    if hasattr(mcp, "_tool_manager") and hasattr(mcp._tool_manager, "_tools"):
        return set(mcp._tool_manager._tools.keys())
    return set()


class TestToolRegistration:
    def test_all_tools_registered(self):
        mcp = FastMCP("test")
        resolver = _make_resolver()
        config = YouTrackConfig(url="https://test.youtrack.cloud", token="perm:test")
        register_all(mcp, resolver, config)

        tools = _get_tool_names(mcp)
        assert len(tools) == 88, f"Expected 88 tools, got {len(tools)}: {sorted(tools)}"

    def test_expected_tools_present(self):
        mcp = FastMCP("test")
        resolver = _make_resolver()
        config = YouTrackConfig(url="https://test.youtrack.cloud", token="perm:test")
        register_all(mcp, resolver, config)

        tools = _get_tool_names(mcp)
        expected = {
            "search_issues", "get_issue", "get_issues", "create_issue", "update_issue", "transition_issue",
            "delete_issue", "get_issue_links", "add_issue_link", "remove_issue_link",
            "add_comment", "update_comment", "delete_comment", "find_comments", "get_my_mentions", "poll_changes",
            "get_top_active_issues", "get_top_blocked_issues", "get_team_dashboard", "get_multi_team_dashboard",
            "get_issues_digest", "get_at_risk_issues",
            "check_task_creation", "get_creation_activity", "get_project_health",
            "list_projects", "get_project_fields", "get_agiles", "get_agile_board", "create_agile_board",
            "delete_agile_board", "get_sprint_board",
            "create_sprint", "update_sprint", "add_issues_to_sprint",
            "get_active_sprint_issues",
            "list_tags", "list_saved_searches", "run_saved_search",
            "audit_issue_list", "compare_issue_lists", "get_roadmap",
            "track_cross_dept_journey", "get_handoff_snapshot",
            "list_instances", "find_issues_for_text", "resolve_ticket_refs",
            "list_attachments", "get_attachment_url", "add_attachment", "count_issues",
            "list_templates", "create_issue_from_template",
            "get_issue_history", "rollback_issue", "get_work_items",
            "add_work_item", "update_work_item", "delete_work_item",
            "get_issue_changes_summary",
            "bulk_update_preview", "bulk_update_execute", "bulk_rollback",
            "get_issues_for_translation", "apply_translations",
            "audit_deadline_changes", "deadline_scorecard", "suggest_managers",
            "get_team_pulse", "get_multi_team_pulse", "get_stuck_handoffs",
            "get_impact_map", "get_deadline_impact",
            "monthly_time_report_by_user", "user_time_summary", "get_release_calendar",
            "get_current_user", "get_instance_url", "search_users", "who_can_read",
            "search_articles", "get_article", "create_article",
            "update_article", "delete_article",
            "add_article_comment", "update_article_comment", "delete_article_comment",
        }
        missing = expected - tools
        extra = tools - expected
        assert not missing, f"Missing tools: {missing}"
        assert not extra, f"Unexpected tools: {extra}"

    def test_read_only_removes_write_tools(self):
        mcp = FastMCP("test")
        resolver = _make_resolver()
        config = YouTrackConfig(
            url="https://test.youtrack.cloud",
            token="perm:test",
            read_only=True,
        )
        register_all(mcp, resolver, config)

        tools = _get_tool_names(mcp)
        for wt in WRITE_TOOLS:
            assert wt not in tools, f"Write tool '{wt}' should be blocked in read-only mode"

    def test_read_only_keeps_read_tools(self):
        mcp = FastMCP("test")
        resolver = _make_resolver()
        config = YouTrackConfig(
            url="https://test.youtrack.cloud",
            token="perm:test",
            read_only=True,
        )
        register_all(mcp, resolver, config)

        tools = _get_tool_names(mcp)
        read_tools = {"search_issues", "get_issue", "list_projects", "get_agiles",
                       "get_issue_history", "get_work_items", "search_users",
                       "get_current_user", "search_articles", "get_article"}
        for rt in read_tools:
            assert rt in tools, f"Read tool '{rt}' should remain in read-only mode"

    def test_disabled_tools_removed(self):
        mcp = FastMCP("test")
        resolver = _make_resolver()
        config = YouTrackConfig(
            url="https://test.youtrack.cloud",
            token="perm:test",
            disabled_tools=frozenset({"delete_issue", "bulk_update_execute"}),
        )
        register_all(mcp, resolver, config)

        tools = _get_tool_names(mcp)
        assert "delete_issue" not in tools
        assert "bulk_update_execute" not in tools
        assert "search_issues" in tools  # not disabled

    def test_disabled_tools_can_remove_read_tools(self):
        mcp = FastMCP("test")
        resolver = _make_resolver()
        config = YouTrackConfig(
            url="https://test.youtrack.cloud",
            token="perm:test",
            disabled_tools=frozenset({"search_issues", "get_impact_map"}),
        )
        register_all(mcp, resolver, config)

        tools = _get_tool_names(mcp)
        assert "search_issues" not in tools
        assert "get_impact_map" not in tools

    def test_unknown_disabled_tool_is_logged(self, caplog):
        """A misspelt DISABLED_TOOLS name leaves the tool on: say so."""
        mcp = FastMCP("test")
        config = YouTrackConfig(
            url="https://test.youtrack.cloud",
            token="perm:test",
            disabled_tools=frozenset({"delete_issue", "delete_isue", "no_such_tool"}),
        )
        with caplog.at_level(logging.WARNING, logger="yt_mcp"):
            register_all(mcp, _make_resolver(), config)

        warnings = [r.getMessage() for r in caplog.records
                    if r.levelno == logging.WARNING and "DISABLED_TOOLS" in r.getMessage()]
        assert len(warnings) == 1
        assert "delete_isue, no_such_tool" in warnings[0]
        assert "delete_issue," not in warnings[0]
        assert "delete_issue" not in _get_tool_names(mcp)

    def test_known_disabled_tools_log_nothing(self, caplog):
        """Names hidden by the core toolset still count as known."""
        mcp = FastMCP("test")
        config = YouTrackConfig(
            url="https://test.youtrack.cloud",
            token="perm:test",
            toolset="core",
            disabled_tools=frozenset({"delete_issue", "get_impact_map"}),
        )
        with caplog.at_level(logging.WARNING, logger="yt_mcp"):
            register_all(mcp, _make_resolver(), config)

        assert not [r for r in caplog.records if "DISABLED_TOOLS" in r.getMessage()]

    def test_write_tools_set_complete(self):
        """Verify WRITE_TOOLS contains all tools that modify data."""
        expected_write = {
            "create_issue", "create_issue_from_template", "update_issue", "transition_issue",
            "delete_issue", "add_comment", "update_comment", "delete_comment",
            "add_attachment",
            "add_issue_link", "remove_issue_link",
            "add_work_item", "update_work_item", "delete_work_item",
            "bulk_update_execute", "bulk_rollback",
            "create_agile_board", "delete_agile_board",
            "create_sprint", "update_sprint", "add_issues_to_sprint",
            "apply_translations", "rollback_issue",
            "create_article", "update_article", "delete_article",
            "add_article_comment", "update_article_comment", "delete_article_comment",
        }
        assert WRITE_TOOLS == expected_write, (
            f"Missing from WRITE_TOOLS: {expected_write - WRITE_TOOLS}\n"
            f"Extra in WRITE_TOOLS: {WRITE_TOOLS - expected_write}"
        )

    def test_no_config_registers_all(self):
        mcp = FastMCP("test")
        resolver = _make_resolver()
        register_all(mcp, resolver, config=None)

        tools = _get_tool_names(mcp)
        assert len(tools) == 88


class TestCoreToolset:
    """YOUTRACK_TOOLSET=core registers exactly the CORE_TOOLS surface (ADR-026)."""

    def _register(self, **cfg_kwargs):
        from yt_mcp.tools import register_all
        mcp = FastMCP("test")
        config = YouTrackConfig(
            url="https://test.youtrack.cloud", token="perm:test", **cfg_kwargs)
        register_all(mcp, _make_resolver(), config)
        return set(mcp._tool_manager._tools.keys())

    def test_core_registers_exactly_core_tools(self):
        from yt_mcp.tools import CORE_TOOLS
        # equality (not subset) also guards CORE_TOOLS against typos:
        # a misspelled entry would make the registered set smaller.
        assert self._register(toolset="core") == set(CORE_TOOLS)

    def test_every_core_tool_exists_in_full(self):
        from yt_mcp.tools import CORE_TOOLS
        full = self._register()
        missing = CORE_TOOLS - full
        assert not missing, f"CORE_TOOLS names not registered by any module: {missing}"

    def test_core_plus_read_only_strips_writes(self):
        from yt_mcp.tools import CORE_TOOLS, WRITE_TOOLS
        names = self._register(toolset="core", read_only=True)
        assert names == set(CORE_TOOLS) - set(WRITE_TOOLS)
        assert "search_issues" in names
        assert "create_issue" not in names

    def test_full_unchanged(self):
        assert len(self._register(toolset="full")) == 88


class TestToolAnnotations:
    """ADR-045: every tool advertises the four MCP hints, derived from role."""

    def _tools(self):
        mcp = FastMCP("test")
        register_all(mcp, _make_resolver(),
                     YouTrackConfig(url="https://test.youtrack.cloud", token="perm:test"))
        return _registered_tools(mcp)

    def test_every_tool_is_annotated(self):
        missing = [n for n, t in self._tools().items() if not t.annotations]
        assert not missing, f"tools without annotations: {missing}"

    def test_read_only_is_derived_from_write_tools(self):
        for name, tool in self._tools().items():
            assert tool.annotations.readOnlyHint == (name not in WRITE_TOOLS), name

    def test_read_tools_are_never_destructive(self):
        for name, tool in self._tools().items():
            if tool.annotations.readOnlyHint:
                assert tool.annotations.destructiveHint is False, name
                assert tool.annotations.idempotentHint is True, name

    def test_deletes_are_flagged_destructive(self):
        """Exhaustive, not a spot check.

        Naming four tools here left the rest unverified: a destructive tool
        could be annotated safe and no test would notice.
        """
        tools = self._tools()
        for name in sorted(DESTRUCTIVE_TOOLS):
            assert tools[name].annotations.destructiveHint is True, name

    def test_every_non_idempotent_tool_is_flagged(self):
        tools = self._tools()
        for name in sorted(NON_IDEMPOTENT_TOOLS):
            assert tools[name].annotations.idempotentHint is False, name

    def test_creates_are_not_idempotent(self):
        tools = self._tools()
        for name in ("create_issue", "add_comment", "create_sprint"):
            assert tools[name].annotations.idempotentHint is False, name

    def test_updates_are_idempotent_but_not_destructive(self):
        a = self._tools()["update_issue"].annotations
        assert a.idempotentHint is True and a.destructiveHint is False

    def test_open_world_everywhere(self):
        # Every tool reaches an external YouTrack instance.
        assert all(t.annotations.openWorldHint is True for t in self._tools().values())

    def test_destructive_and_non_idempotent_sets_are_write_tools(self):
        # A name in either set that is not a write tool is a typo that would
        # silently annotate nothing.
        assert DESTRUCTIVE_TOOLS <= WRITE_TOOLS
        assert NON_IDEMPOTENT_TOOLS <= WRITE_TOOLS

    def test_all_four_hints_are_literal_in_source(self):
        """ADR-047: the four hint names appear verbatim at every decorator.

        A registry that analyses source rather than calling tools/list
        cannot resolve a helper — `annotations=read_only()` reads as no
        hints at all. Only the identifiers themselves are portable across
        readers, so this pins them rather than trusting a convention.
        """
        import pathlib
        import re
        HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
        root = pathlib.Path(__file__).resolve().parents[1] / "src" / "yt_mcp" / "tools"
        decorators, bad = 0, []
        for path in root.rglob("*.py"):
            src = path.read_text()
            if "@mcp.tool(" not in src:
                continue
            for m in re.finditer(r"@mcp\.tool\(.*?\)\)\n", src, re.S):
                decorators += 1
                if any(h not in m.group(0) for h in HINTS):
                    bad.append(f"{path.name}:{src[:m.start()].count(chr(10)) + 1}")
            # a bare decorator declares nothing at all
            for n, line in enumerate(src.splitlines(), 1):
                if re.match(r"\s*@mcp\.tool\(\s*\)\s*$", line):
                    bad.append(f"{path.name}:{n} (bare)")
        assert not bad, f"decorators without all four literal hints: {bad}"
        assert decorators >= 84, f"only {decorators} decorators scanned — regex drifted"

    def test_backstop_fills_a_tool_that_declared_nothing(self):
        """The runtime pass is a safety net; an untested one is not a net.

        No shipped tool relies on it — every decorator declares its hints —
        so this is the only place its contract is exercised: a bare
        registration must still end up annotated, and correctly.
        """
        from yt_mcp.tools import _annotate_tools

        mcp = FastMCP("test")

        @mcp.tool()
        async def delete_issue(issue_id: str) -> str:  # a known write tool
            """Stand-in for a tool registered without annotations."""
            return ""

        @mcp.tool()
        async def search_issues(query: str) -> str:  # a known read tool
            """Stand-in for a read tool registered without annotations."""
            return ""

        tools = _registered_tools(mcp)
        assert all(t.annotations is None for t in tools.values())
        _annotate_tools(tools)
        assert tools["search_issues"].annotations.readOnlyHint is True
        assert tools["delete_issue"].annotations.readOnlyHint is False
        assert tools["delete_issue"].annotations.destructiveHint is True

    def test_backstop_never_overwrites_a_declaration(self):
        """A declared value wins: the net fills gaps, it does not correct."""
        from mcp.types import ToolAnnotations

        from yt_mcp.tools import _annotate_tools

        mcp = FastMCP("test")

        @mcp.tool(annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False,
            idempotentHint=True, openWorldHint=True))
        async def some_read_tool(x: str = "") -> str:
            """Declared explicitly."""
            return ""

        tools = _registered_tools(mcp)
        _annotate_tools(tools)
        assert tools["some_read_tool"].annotations.readOnlyHint is True
