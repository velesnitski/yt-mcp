import asyncio
import re
from datetime import datetime, timezone

import httpx

from mcp.types import ToolAnnotations
from yt_mcp.resolver import InstanceResolver
from yt_mcp.errors import UserInputError
from yt_mcp.formatters import format_value, parse_issue_id
from yt_mcp.tools.time_report import _WORK_ITEM_FIELDS, _fetch_work_items, _fmt_minutes, _plural


# A YouTrack entity id is `<digits>-<digits>` (e.g. `251-9`). Matching
# loosely — a leading digit plus any hyphen — would capture perfectly ordinary
# type NAMES like "1-on-1" or "24-7 oncall" and send them as ids.
_ENTITY_ID_RE = re.compile(r"^\d+-\d+$")

_WORK_ITEM_TYPES_PATH = "/api/admin/timeTrackingSettings/workItemTypes"


async def _work_items_by_query(client, query: str, since: str, until: str) -> str:
    """Logged time per issue matching `query`, largest first (ADR-078).

    One paged read of the top-level work-items endpoint, the same one the
    time reports use: it filters by issue query and work date server-side,
    so there is no per-issue request.
    """
    params = {"fields": _WORK_ITEM_FIELDS, "query": query}
    if since:
        params["startDate"] = since
    if until:
        params["endDate"] = until
    items, truncated = await _fetch_work_items(client, params)
    period = f" in {since or '…'} → {until or 'now'}" if since or until else ""
    if not items:
        return f"No work items found for `{query}`{period}."

    per_issue: dict[str, dict] = {}
    for item in items:
        iid = (item.get("issue") or {}).get("idReadable") or "?"
        row = per_issue.setdefault(iid, {"minutes": 0, "entries": 0, "authors": set()})
        row["minutes"] += (item.get("duration") or {}).get("minutes") or 0
        row["entries"] += 1
        author = item.get("author") or {}
        row["authors"].add(author.get("name") or author.get("login") or "?")

    total = sum(r["minutes"] for r in per_issue.values())
    lines = [f"## Work items for `{query}`{period}", ""]
    for iid, row in sorted(per_issue.items(), key=lambda kv: (-kv[1]["minutes"], kv[0])):
        lines.append(
            f"- **{iid}**: {_fmt_minutes(row['minutes'])} "
            f"({_plural(row['entries'], 'entry')}, by {', '.join(sorted(row['authors']))})"
        )
    lines.append(
        f"\n**Total:** {_fmt_minutes(total)} across {_plural(len(per_issue), 'issue')}"
    )
    if truncated:
        lines.append(f"_Stopped at {len(items)} entries — narrow the query or dates._")
    lines.append("_Entries of one issue: get_work_items(issue_id=…)._")
    return "\n".join(lines)


async def _work_type_payload(client, work_type: str) -> dict:
    """Build the `type` reference for a work item, resolving a name to an id.

    This endpoint will not look a WorkItemType up by name: posting
    `{"name": ...}` fails with "unable to locate a WorkItemType-type entity
    unless its ID is also provided". The caller here is usually a model,
    which knows the human name ("Development") and cannot know the opaque
    id, so we resolve the name ourselves instead of pushing that lookup onto
    the caller.

    Reading the type catalogue needs admin rights. When the token lacks them
    we fall back to sending the name and let YouTrack answer — no worse than
    before, and it keeps a low-privilege token working for every other field.
    """
    work_type = work_type.strip()
    if _ENTITY_ID_RE.match(work_type):
        return {"id": work_type}

    try:
        types = await client.get(_WORK_ITEM_TYPES_PATH, params={"fields": "id,name"})
    except (ValueError, httpx.HTTPStatusError):
        # YouTrackPermissionError (a ValueError) or any admin-endpoint refusal.
        return {"name": work_type}

    # A refusal or an error payload can arrive shaped as a dict rather than the
    # documented list; iterating that yields strings and blows up on .get.
    if not isinstance(types, list) or not types:
        return {"name": work_type}

    wanted = work_type.lower()
    for t in types:
        if (t.get("name") or "").strip().lower() == wanted and t.get("id"):
            return {"id": t["id"]}

    known = ", ".join(sorted(t["name"] for t in types if t.get("name"))) or "none defined"
    raise UserInputError(
        f"Unknown work type '{work_type}'. Available types: {known}."
    )


def register(mcp, resolver: InstanceResolver):

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_issue_history(issue_id: str, max_results: int = 20, instance: str = "") -> str:
        """Get the change history of a YouTrack issue.

        Args:
            issue_id: Issue ID or URL
            max_results: Max activities (default: 20)
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        activities = await client.get(
            f"/api/issues/{issue_id}/activities",
            params={
                "fields": "id,timestamp,author(name),field(name),"
                "added(name,text),removed(name,text)",
                "categories": "CustomFieldCategory,SummaryCategory,DescriptionCategory",
                "$top": str(max_results),
            },
        )

        if not activities:
            return f"No change history found for **{issue_id}**."

        lines = [f"## Change history for {issue_id}", ""]
        for a in activities:
            field = (a.get("field") or {}).get("name", "?")
            added = format_value(a.get("added"))
            removed = format_value(a.get("removed"))
            author = (a.get("author") or {}).get("name", "?")
            ts = datetime.fromtimestamp(
                (a.get("timestamp") or 0) / 1000, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M UTC")
            activity_id = a.get("id", "?")
            lines.append(
                f"- `{activity_id}` **{field}**: {removed} → {added} "
                f"(by {author}, {ts})"
            )

        return "\n".join(lines)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=True))
    async def rollback_issue(issue_id: str, activity_id: str, instance: str = "") -> str:
        """Rollback a specific change by restoring the previous value.

        Args:
            issue_id: Issue ID or URL
            activity_id: Activity ID from get_issue_history
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        activities = await client.get(
            f"/api/issues/{issue_id}/activities",
            params={
                "fields": "id,field(name),added(name,text),removed(name,text)",
                "categories": "CustomFieldCategory,SummaryCategory,DescriptionCategory",
                "$top": 100,
            },
        )

        target = None
        for a in activities:
            if a.get("id") == activity_id:
                target = a
                break

        if not target:
            return f"Activity `{activity_id}` not found for **{issue_id}**."

        field_name = (target.get("field") or {}).get("name", "")
        removed = target.get("removed")

        if field_name.lower() == "summary":
            if isinstance(removed, str):
                await client.post(
                    f"/api/issues/{issue_id}", json={"summary": removed}
                )
                return (
                    f"Rolled back **{issue_id}** summary:\n"
                    f"**Restored:** {removed}"
                )
            return "Cannot determine old summary value."

        if field_name.lower() == "description":
            old_desc = removed if isinstance(removed, str) else ""
            await client.post(
                f"/api/issues/{issue_id}", json={"description": old_desc}
            )
            return f"Rolled back **{issue_id}** description to previous version."

        if isinstance(removed, list) and removed:
            old_value = removed[0].get("name", "")
        elif isinstance(removed, list) and not removed:
            old_value = ""
        else:
            old_value = str(removed) if removed else ""

        if not old_value:
            return (
                f"Cannot rollback **{field_name}** — previous value was empty. "
                f"Use `update_issue` to manually set the desired value."
            )

        await client.execute_command(issue_id, f"{field_name} {old_value}")
        return (
            f"Rolled back **{issue_id}**:\n"
            f"**{field_name}:** restored to **{old_value}**"
        )

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_work_items(
        issue_id: str = "",
        instance: str = "",
        since: str = "",
        until: str = "",
        include_text: bool = False,
        query: str = "",
    ) -> str:
        """Get time tracking work items for one issue, or time totals for
        every issue matching a query.

        Pass exactly one of `issue_id` (every entry of that issue) or `query`
        (a YouTrack issue query such as `project: PROJ` — returns logged time
        per matching issue, largest first; use `since`/`until` to bound it).

        Work-item text is truncated by default — entries often carry
        multi-paragraph work journals, which once cost ~4K tokens for a
        single issue. Pass include_text=True for the full notes.

        Args:
            issue_id: Issue ID or URL
            instance: YouTrack instance (optional)
            since: Only work items dated on/after this day, YYYY-MM-DD (optional)
            until: Only work items dated on/before this day, YYYY-MM-DD (optional)
            include_text: Full work-item notes instead of a 200-char preview
            query: YouTrack issue query, instead of issue_id
        """
        if bool(issue_id) == bool(query):
            raise UserInputError("Pass exactly one of issue_id or query.")
        bounds = {}
        for label, value in (("since", since), ("until", until)):
            if value:
                try:
                    bounds[label] = datetime.strptime(value, "%Y-%m-%d").replace(
                        tzinfo=timezone.utc
                    )
                except ValueError:
                    raise UserInputError(f"{label} must be YYYY-MM-DD, got {value!r}")

        if query:
            return await _work_items_by_query(
                resolver.resolve(instance), query, since, until)

        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        items = await client.get(
            f"/api/issues/{issue_id}/timeTracking/workItems",
            params={
                "fields": "id,date,duration(minutes),author(name),text,type(name)",
            },
        )

        if bounds:
            # The per-issue endpoint has no date params — filter client-side
            # on the epoch-ms work date (end bound inclusive: whole day).
            start_ms = bounds["since"].timestamp() * 1000 if "since" in bounds else None
            end_ms = (
                bounds["until"].timestamp() * 1000 + 86_399_999
                if "until" in bounds
                else None
            )
            items = [
                i for i in items
                if i.get("date") is not None
                and (start_ms is None or i["date"] >= start_ms)
                and (end_ms is None or i["date"] <= end_ms)
            ]

        if not items:
            period = f" in {since or '…'} → {until or 'now'}" if bounds else ""
            return f"No work items found for **{issue_id}**{period}."

        lines = [f"## Work items for {issue_id}", ""]
        total_minutes = 0
        for item in items:
            date_ms = item.get("date")
            if date_ms:
                date_str = datetime.fromtimestamp(
                    date_ms / 1000, tz=timezone.utc
                ).strftime("%Y-%m-%d")
            else:
                date_str = "?"

            duration = item.get("duration", {})
            minutes = duration.get("minutes", 0) if duration else 0
            total_minutes += minutes

            author = (item.get("author") or {}).get("name", "?")
            text = (item.get("text") or "") or ""
            if text and not include_text and len(text) > 200:
                text = text[:200].rstrip() + f"… (+{len(text) - 200} chars, include_text=True for full)"
            text_str = f" — {text}" if text else ""
            item_id = item.get("id", "?")
            work_type = item.get("type", {})
            type_str = f" [{work_type.get('name', '')}]" if work_type and work_type.get("name") else ""

            lines.append(f"- `{item_id}` {date_str}: **{_fmt_minutes(minutes)}** by {author}{type_str}{text_str}")

        lines.append(f"\n**Total:** {_fmt_minutes(total_minutes)}")

        return "\n".join(lines)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False,
        idempotentHint=False, openWorldHint=True))
    async def add_work_item(
        issue_id: str,
        duration_minutes: int,
        date: str = "",
        description: str = "",
        work_type: str = "",
        instance: str = "",
    ) -> str:
        """Log time on a YouTrack issue.

        Args:
            issue_id: Issue ID or URL
            duration_minutes: Time spent in minutes
            date: Date YYYY-MM-DD (default: today)
            description: Work description (optional)
            work_type: Work type name as shown in YouTrack, e.g.
                "Development" (a WorkItemType id like 251-9 also works)
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        if duration_minutes <= 0:
            return "Duration must be positive."

        payload: dict = {
            "duration": {"minutes": duration_minutes},
        }

        if date:
            try:
                dt = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                payload["date"] = int(dt.timestamp() * 1000)
            except ValueError:
                return f"Invalid date format: `{date}`. Use YYYY-MM-DD."

        if description:
            payload["text"] = description

        if work_type.strip():
            payload["type"] = await _work_type_payload(client, work_type)

        data = await client.post(
            f"/api/issues/{issue_id}/timeTracking/workItems",
            json=payload,
        )

        if duration_minutes >= 60:
            dur_str = f"{duration_minutes // 60}h {duration_minutes % 60}m" if duration_minutes % 60 else f"{duration_minutes // 60}h"
        else:
            dur_str = f"{duration_minutes}m"

        item_id = data.get("id", "?") if data else "?"
        date_str = date or "today"
        desc_str = f" — {description}" if description else ""
        type_str = f" [{work_type}]" if work_type else ""
        return f"Logged **{dur_str}** on **{issue_id}** ({date_str}){type_str}{desc_str}\n**Work item ID:** `{item_id}`"

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def update_work_item(
        issue_id: str,
        work_item_id: str,
        duration_minutes: int = 0,
        date: str = "",
        description: str = "",
        instance: str = "",
    ) -> str:
        """Update a work item. Returns previous values for rollback.

        Args:
            issue_id: Issue ID or URL
            work_item_id: Work item ID
            duration_minutes: New duration in minutes (0 = keep)
            date: New date YYYY-MM-DD (empty = keep)
            description: New description (empty = keep)
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        payload: dict = {}

        if duration_minutes > 0:
            payload["duration"] = {"minutes": duration_minutes}
        if date:
            try:
                dt = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                payload["date"] = int(dt.timestamp() * 1000)
            except ValueError:
                return f"Invalid date format: `{date}`. Use YYYY-MM-DD."
        if description:
            payload["text"] = description

        if not payload:
            return "Nothing to update — provide at least one field."

        # Fetch old values before updating
        old = await client.get(
            f"/api/issues/{issue_id}/timeTracking/workItems/{work_item_id}",
            params={"fields": "duration(minutes),date,text"},
        )
        old_duration = old.get("duration", {})
        old_minutes = old_duration.get("minutes", 0) if old_duration else 0
        old_date_ms = old.get("date")
        old_date_str = ""
        if old_date_ms:
            old_date_str = datetime.fromtimestamp(
                old_date_ms / 1000, tz=timezone.utc
            ).strftime("%Y-%m-%d")
        old_text = (old.get("text") or "")

        await client.post(
            f"/api/issues/{issue_id}/timeTracking/workItems/{work_item_id}",
            json=payload,
        )

        parts = [f"Updated work item `{work_item_id}` on **{issue_id}**:"]
        if duration_minutes > 0:
            if duration_minutes >= 60:
                dur_str = f"{duration_minutes // 60}h {duration_minutes % 60}m" if duration_minutes % 60 else f"{duration_minutes // 60}h"
            else:
                dur_str = f"{duration_minutes}m"
            if old_minutes >= 60:
                old_dur_str = f"{old_minutes // 60}h {old_minutes % 60}m" if old_minutes % 60 else f"{old_minutes // 60}h"
            else:
                old_dur_str = f"{old_minutes}m"
            parts.append(f"**Duration:** {old_dur_str} → {dur_str}")
        if date:
            parts.append(f"**Date:** {old_date_str} → {date}")
        if description:
            parts.append(f"**Description:** {old_text or '(empty)'} → {description}")
        parts.append("")
        parts.append(
            f"To restore, call `update_work_item` with: "
            f"duration_minutes={old_minutes}, date=\"{old_date_str}\""
        )
        return "\n".join(parts)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=True))
    async def delete_work_item(issue_id: str, work_item_id: str, instance: str = "") -> str:
        """Delete a work item. Returns deleted details for restoration.

        Args:
            issue_id: Issue ID or URL
            work_item_id: Work item ID
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        # Fetch details before deleting
        old = await client.get(
            f"/api/issues/{issue_id}/timeTracking/workItems/{work_item_id}",
            params={"fields": "duration(minutes),date,text,author(name),type(name)"},
        )
        old_duration = old.get("duration", {})
        old_minutes = old_duration.get("minutes", 0) if old_duration else 0
        old_date_ms = old.get("date")
        old_date_str = ""
        if old_date_ms:
            old_date_str = datetime.fromtimestamp(
                old_date_ms / 1000, tz=timezone.utc
            ).strftime("%Y-%m-%d")
        old_text = (old.get("text") or "")
        old_author = (old.get("author") or {}).get("name", "?") if old else "?"
        old_type = old.get("type", {})
        old_type_str = (old_type.get("name") or "") if old_type else ""

        await client.delete(
            f"/api/issues/{issue_id}/timeTracking/workItems/{work_item_id}"
        )

        if old_minutes >= 60:
            dur_str = f"{old_minutes // 60}h {old_minutes % 60}m" if old_minutes % 60 else f"{old_minutes // 60}h"
        else:
            dur_str = f"{old_minutes}m"

        parts = [f"Work item `{work_item_id}` deleted from **{issue_id}**."]
        parts.append(f"**Duration:** {dur_str}")
        parts.append(f"**Date:** {old_date_str}")
        parts.append(f"**Author:** {old_author}")
        if old_type_str:
            parts.append(f"**Type:** {old_type_str}")
        if old_text:
            parts.append(f"**Description:** {old_text[:300]}")
        parts.append("")
        parts.append(
            f"To restore, call `add_work_item` with: "
            f"duration_minutes={old_minutes}, date=\"{old_date_str}\""
        )
        return "\n".join(parts)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_issue_changes_summary(
        issue_id: str,
        since: str = "",
        instance: str = "",
    ) -> str:
        """Get a compact summary of issue changes: state transitions, comments, time logged.

        Args:
            issue_id: Issue ID or URL
            since: ISO date filter (optional, e.g. '2026-03-01')
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        # Fetch activities and issue info in parallel
        activities, issue_data = await asyncio.gather(
            client.get(
                f"/api/issues/{issue_id}/activities",
                params={
                    "fields": "id,timestamp,author(name),field(name),"
                    "added(name,text),removed(name,text)",
                    "categories": "CustomFieldCategory,SummaryCategory,"
                    "DescriptionCategory,CommentsCategory,SpentTimeCategory",
                    "$top": 500,
                },
            ),
            client.get(
                f"/api/issues/{issue_id}",
                params={
                    "fields": "idReadable,summary,created,reporter(name),"
                    "customFields(name,value(name))",
                },
            ),
        )

        # Parse since filter
        since_ts = 0
        if since:
            try:
                since_dt = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                since_ts = int(since_dt.timestamp() * 1000)
            except ValueError:
                pass

        # Filter by since
        if since_ts:
            activities = [a for a in activities if a.get("timestamp", 0) >= since_ts]

        # Extract state transitions
        state_transitions = []
        for a in activities:
            field_name = (a.get("field") or {}).get("name", "")
            if field_name == "State":
                added = a.get("added")
                ts = a.get("timestamp", 0)
                if isinstance(added, list) and added:
                    new_state = added[0].get("name", "?")
                elif isinstance(added, dict):
                    new_state = (added.get("name") or "?")
                else:
                    continue
                date_str = datetime.fromtimestamp(
                    ts / 1000, tz=timezone.utc
                ).strftime("%b %d")
                state_transitions.append((ts, new_state, date_str))

        # Extract comment info
        comment_authors: dict[str, int] = {}
        comment_count = 0
        for a in activities:
            field_name = (a.get("field") or {}).get("name", "")
            if field_name == "comments":
                added = a.get("added")
                if added:
                    comment_count += 1 if not isinstance(added, list) else len(added)
                    author = (a.get("author") or {}).get("name", "?")
                    comment_authors[author] = comment_authors.get(author, 0) + (
                        1 if not isinstance(added, list) else len(added)
                    )

        # Extract time logged
        total_minutes = 0
        time_authors: dict[str, int] = {}
        for a in activities:
            field_name = (a.get("field") or {}).get("name", "")
            if field_name == "Spent time":
                added = a.get("added")
                author = (a.get("author") or {}).get("name", "?")
                # Spent time added is typically a duration value
                if isinstance(added, list) and added:
                    for item in added:
                        mins = item.get("minutes", 0)
                        total_minutes += mins
                        time_authors[author] = time_authors.get(author, 0) + mins

        # Last activity
        last_activity_ts = 0
        last_activity_desc = ""
        for a in activities:
            ts = a.get("timestamp", 0)
            if ts > last_activity_ts:
                last_activity_ts = ts
                field_name = (a.get("field") or {}).get("name", "?")
                last_activity_desc = field_name

        # Build output
        created_ms = issue_data.get("created")
        created_str = ""
        if created_ms:
            created_str = datetime.fromtimestamp(
                created_ms / 1000, tz=timezone.utc
            ).strftime("%Y-%m-%d")
        reporter = issue_data.get("reporter", {})
        reporter_name = (reporter.get("name") or "?") if reporter else "?"

        from yt_mcp.formatters import _resolve_state
        current_state = _resolve_state(issue_data)

        parts = [f"## {issue_data.get('idReadable', issue_id)} — Change Summary"]

        if created_str:
            parts.append(f"**Created:** {created_str} by {reporter_name}")

        # State transitions line
        if state_transitions:
            transitions_str = " → ".join(
                f"{s} ({d})" for _, s, d in state_transitions
            )
            parts.append(f"**State transitions:** {transitions_str}")

        # Time in current state
        if state_transitions:
            last_state_ts = state_transitions[-1][0]
            days_in_state = (
                datetime.now(tz=timezone.utc)
                - datetime.fromtimestamp(last_state_ts / 1000, tz=timezone.utc)
            ).days
            parts.append(f"**Current state:** {current_state} ({days_in_state} days)")
        else:
            parts.append(f"**Current state:** {current_state}")

        # Comments
        if comment_count:
            authors_str = ", ".join(
                f"{name}" for name in comment_authors.keys()
            )
            parts.append(f"**Comments:** {comment_count} (by {authors_str})")

        # Time logged
        if total_minutes:
            if total_minutes >= 60:
                time_str = f"{total_minutes // 60}h {total_minutes % 60}m" if total_minutes % 60 else f"{total_minutes // 60}h"
            else:
                time_str = f"{total_minutes} min"
            authors_str = ", ".join(time_authors.keys())
            parts.append(f"**Time logged:** {time_str} (by {authors_str})")

        # Last activity
        if last_activity_ts:
            last_date = datetime.fromtimestamp(
                last_activity_ts / 1000, tz=timezone.utc
            ).strftime("%Y-%m-%d")
            parts.append(f"**Last activity:** {last_date} ({last_activity_desc})")

        return "\n".join(parts)
