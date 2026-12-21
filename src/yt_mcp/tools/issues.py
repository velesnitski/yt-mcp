import json
import re

import httpx
from datetime import datetime, timezone

from mcp.types import ToolAnnotations
from yt_mcp import lookups
from yt_mcp.fanout import READ_CONCURRENCY, bounded_map
from yt_mcp.query_hints import visible_to_note
from yt_mcp.resolver import InstanceResolver
from yt_mcp.errors import UserInputError, YouTrackPermissionError
from yt_mcp.formatters import LIST_FIELDS, format_issue_list, format_issue_detail, _resolve_state, _resolve_assignee, _get_custom_field, parse_issue_id, compact_lines, normalize_issue, split_service_comments, clip_text
from yt_mcp.commands import (
    CMD_FIELD_RE, CMD_KEYWORDS,
    apply_field_commands, cmd_error_text, get_project_field_names,
    make_field_names_getter, split_field_clauses, strip_braces,
)

# Backwards-compatible aliases (tests and older callers import these here).
_CMD_FIELD_RE = CMD_FIELD_RE
_CMD_KEYWORDS = CMD_KEYWORDS
_cmd_error_text = cmd_error_text
_get_project_field_names = get_project_field_names

def _split_command_with_field_names(command: str, field_names: list[str]) -> list[str]:
    from yt_mcp.commands import split_command
    return split_command(command, field_names)


async def _get_required_fields_info(client, project_id: str, project_short: str) -> str:
    """Best-effort required-fields hint to help the LLM fix a failed command.

    Uses /api/admin/projects/{id}/customFields — the only custom-fields
    resource (/api/projects/{id}/customFields 404s). The hint is optional: a
    non-admin user may get an empty or forbidden response there, so any failure
    (permission, parse, shape) just yields "" rather than raising.
    """
    try:
        fields = await client.get(
            f"/api/admin/projects/{project_id}/customFields",
            params={"fields": "field(name),canBeEmpty,bundle(values(name,archived))"},
        )
    except (httpx.HTTPStatusError, ValueError, KeyError):
        return ""
    lines = ["**Required fields for this project:**"]
    for f in fields:
        if f.get("canBeEmpty", True):
            continue
        name = (f.get("field") or {}).get("name", "?")
        bundle = f.get("bundle")
        if bundle and bundle.get("values"):
            vals = [v["name"] for v in bundle["values"] if not v.get("archived")]
            lines.append(f"- **{name}**: {', '.join(vals)}")
        else:
            lines.append(f"- **{name}**")
    return "\n".join(lines) if len(lines) > 1 else ""


async def _assignee_login(client, value: str) -> str:
    """Turn a display name into the login the command grammar requires.

    `Assignee Firstname Lastname` is rejected with "Assignee expected:
    Firstname Lastname" — the server echoes back exactly what it was given,
    because the command wants a login. A caller (usually a model) naturally
    has the display name, so resolve it against the user directory.

    Conservative by design: only an exact, unique, case-insensitive match on
    the full name is substituted. Anything else — a login already, `me`, no
    match, several matches, or a directory the token cannot read — passes
    through unchanged, so behaviour is never worse than before.
    """
    value = value.strip()
    if not value or " " not in value:
        return value  # a login, `me`, or empty
    try:
        users = await client.get(
            "/api/users",
            params={"query": value, "fields": "login,fullName,name", "$top": "10"},
        )
    except (ValueError, httpx.HTTPStatusError):
        return value
    if not isinstance(users, list):
        return value
    wanted = value.lower()
    hits = [
        u for u in users
        if isinstance(u, dict) and u.get("login")
        and wanted in {(u.get("fullName") or "").strip().lower(),
                       (u.get("name") or "").strip().lower()}
    ]
    return hits[0]["login"] if len(hits) == 1 else value


# A query with no `field:` operator, `#tag` or `{named period}` is free text.
_HAS_OPERATOR = re.compile(r"\w\s*:|#|\{")
# Results at which a free-text match is more likely a missed operator than an answer.
_BROAD_TEXT_MATCH = 20


_ISSUE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")


def _default_name(resolver) -> str:
    name = getattr(resolver, "default_name", "")
    return name if isinstance(name, str) else ""


async def _owners_by_key(resolver, client, ids: list[str]) -> dict[str, list]:
    """For each ID, the (instance, client) pairs to try, best first.

    Single-instance setups (and test doubles without a real resolver) get
    the resolved client only. Otherwise the instances whose project list
    holds the ID's key come first, the resolved client leading among them,
    then the resolved client as a last resort for keys no list mentions.
    """
    named = resolver.named_clients() if hasattr(resolver, "named_clients") else None
    if not isinstance(named, list) or len(named) < 2:
        name = next((n for n, c in named or [] if c is client), "") if isinstance(named, list) else ""
        return {i: [(name, client)] for i in ids}
    lists = await bounded_map(lambda nc: nc[1].list_projects_cached(), named)
    keys_of = {n: {(p.get("shortName") or "").upper() for p in ps} for (n, _), ps in zip(named, lists)}
    first = next((n for n, c in named if c is client), named[0][0])
    order = sorted(named, key=lambda nc: nc[0] != first)
    out = {}
    for iid in ids:
        key = iid.rsplit("-", 1)[0].upper()
        opts = [(n, c) for n, c in order if key in keys_of[n]]
        if not any(c is client for _, c in opts):
            opts.append((first, client))
        out[iid] = opts
    return out

def register(mcp, resolver: InstanceResolver):

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def search_issues(query: str, max_results: int = 50, instance: str = "") -> str:
        """Search YouTrack issues using query syntax. Use named periods in curly braces for relative dates.

        Bare words are a FREE-TEXT match across summaries, descriptions and
        comments, so a multi-word phrase matches any issue containing any of
        its words. To scope by field, use operators: `project: KEY`,
        `State: {In Progress}`, `Assignee: login`, `#tag`, `created: {Last week}`,
        `resolved date: 2026-01-01 .. 2026-01-31`. Combine them with spaces.

        Each issue with links gets a `↳ links:` line listing the linked
        issues and their state (dependencies, subtasks, duplicates).

        `visible to: login` matches only issues restricted to that user or
        group, not every issue they can read; who_can_read checks access.

        Args:
            query: YouTrack search query
            max_results: Max results (default: 50)
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance)
        data = await client.get(
            "/api/issues",
            params={
                "query": query,
                "fields": LIST_FIELDS,
                "$top": str(max_results),
            },
        )
        result = format_issue_list(data)

        count = len(data)
        if count == 0:
            return result + visible_to_note(query, 0)
        header = f"**Found: {count} issues**"
        if count >= max_results:
            header += f" (showing first {max_results}, more may exist)"
        hint = ""
        if count >= min(_BROAD_TEXT_MATCH, max_results) and not _HAS_OPERATOR.search(query):
            # A bare phrase is a free-text match, and a large result set from
            # one is usually a query that meant a field. Without this line the
            # answer is indistinguishable from a correct one.
            hint = (
                f"\n\n_{count} results from a free-text match. To scope by field, "
                "use operators such as `project: KEY`, `State: {…}`, "
                "`Assignee: login` or `#tag`._"
            )
        return f"{header}\n\n{result}{hint}"

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_issue(
        issue_id: str,
        include_comments: bool = True,
        format: str = "report",
        fields: str = "",
        instance: str = "",
        include_bots: bool = False,
        comment_chars: int = 200,
        description_chars: int = -1,
    ) -> str:
        """Get full details of a YouTrack issue.

        Default returns a markdown render (chat-friendly). `format="json"`
        returns a normalized JSON dict — flat keys for id/summary/state/
        assignee + assignee_login, a `tags` list, a `custom_fields` dict
        (custom field name → value), and a `links` list. Matches the JSON
        shape used by pulse and handoffs so consumers see one consistent
        structure across tools.

        Use `fields` to override the field selector for power callers
        who need specific YT response fields. When `fields` is set and
        `format="json"`, the raw YT response is returned unaltered (no
        normalization, full control). When `fields` is set and
        `format="report"`, the markdown render may be sparse if the
        selector is narrower than the default.

        Args:
            issue_id: Issue ID or URL.
            include_comments: Include comments in default selector (default: True).
            format: "report" (default markdown) or "json" (normalized dict).
            fields: Override the YT `fields` selector. Empty uses a richer
                default with login on assignee, `presentation`/`text` on
                custom-field values, and tags + created.
            instance: YouTrack instance (optional).
            include_bots: Also show workflow-automation nags and service
                stamps in comments (hidden by default; the hidden count is
                always reported).
            comment_chars: Per-comment truncation in compact mode
                (default: 200; 0 = untruncated).
            description_chars: Description cap in the report format, in
                characters. 0 = full text; -1 (default) keeps the mode's
                default (compact mode caps at 500, the full report does not).
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)

        if fields:
            field_set = fields
        else:
            # Default selector — richer than the historical set. Adds login
            # to assignee/comment-author (live YT filter URLs) and
            # presentation/text to custom-field values (deadlines, free-text).
            field_set = (
                "idReadable,summary,description,state(name),priority(name),"
                "assignee(login,name),created,updated,resolved,"
                "tags(name),customFields(name,value(name,login,presentation,text)),"
                "links(direction,linkType(name),issues(idReadable,summary,state(name),"
                "customFields(name,value(name))))"
            )
            if include_comments:
                field_set += ",comments(id,text,author(login,name),created)"

        data = await client.get(
            f"/api/issues/{issue_id}",
            params={"fields": field_set},
        )

        hidden = 0
        if data.get("comments") and not include_bots:
            data["comments"], hidden = split_service_comments(data["comments"])

        if format == "json":
            # Power override: caller asked for specific fields — return raw
            # so they get exactly what they requested. Otherwise normalize
            # to the cross-tool JSON shape.
            payload = data if fields else normalize_issue(data, include_comments=include_comments)
            if hidden and isinstance(payload, dict):
                payload["comments_hidden"] = hidden
            return json.dumps(payload, indent=2, ensure_ascii=False)
        out = format_issue_detail(
            data, comment_chars=comment_chars,
            description_chars=None if description_chars < 0 else description_chars)
        if hidden:
            out += f"\n_({hidden} service/bot comments hidden — include_bots=True to show)_"
        return out

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_issues(
        ids: str,
        fields: str = "",
        format: str = "report",
        include_comments: bool = False,
        instance: str = "",
        description_chars: int = 2000,
    ) -> str:
        """Batch-fetch multiple issues in one round-trip.

        Composes a single `#A or #B or #C` query so a 20-issue enrichment
        pass takes one HTTP request instead of twenty. Useful when you
        already have a known ID list (active-focus picks, stuck-handoff
        IDs, daily-summary references). One unknown or malformed ID never
        fails the batch: it is reported per item as not found. JSON items
        carry `url`, so callers never build links by hand.

        Reuses `get_issue`'s default field set + `normalize_issue` for
        consistent JSON shape across tools. Default `include_comments=False`
        because batch mode usually doesn't need them and they're heavy.

        Args:
            ids: Comma-separated issue IDs or URLs (PROJ-1, PROJ-2, ...).
                Up to ~100 IDs per call — large lists should be split
                across multiple calls.
            fields: Override the YT field selector. Empty uses
                `get_issue`'s expanded default.
            format: "report" (default compact list) or "json" (array of
                normalized issue dicts).
            include_comments: Include comments in the response
                (default False — batch mode rarely needs them).
            instance: YouTrack instance (optional).
            description_chars: In `format="json"`, cap each description and
                comment text at this many characters, with a marker giving
                the dropped length (default 2000; 0 = full text). A batch of
                long specs otherwise returns tens of thousands of tokens;
                use `get_issue` for one issue's full text.
        """
        client = resolver.resolve(instance)
        # Parse IDs, stripping URLs and whitespace.
        id_list = [parse_issue_id(s.strip()) for s in ids.split(",") if s.strip()]
        if not id_list:
            return "No issue IDs provided."

        # URL length scales with both ID count and selector size. ~100 IDs is
        # a safe upper bound for a typical YT deployment; warn rather than
        # silently truncate.
        if len(id_list) > 100:
            return (
                f"Too many IDs ({len(id_list)}): YT query URL length limits "
                "batch fetches to ~100 per call. Split into smaller batches."
            )

        # Same ID twice is one issue; a token that is not KEY-123 cannot be
        # an issue and must not reach the query, where it fails the parse.
        id_list = list(dict.fromkeys(id_list))
        valid = [i for i in id_list if _ISSUE_ID_RE.fullmatch(i)]

        if fields:
            field_set = fields
        else:
            field_set = (
                "idReadable,summary,description,state(name),priority(name),"
                "assignee(login,name),created,updated,resolved,"
                "tags(name),customFields(name,value(name,login,presentation,text)),"
                "links(direction,linkType(name),issues(idReadable,summary,state(name),"
                "customFields(name,value(name))))"
            )
            if include_comments:
                field_set += ",comments(id,text,author(login,name),created)"

        async def _fetch_batch(c, ids: list[str]) -> list:
            try:
                return await c.get(
                    "/api/issues",
                    params={"query": " or ".join(f"#{iid}" for iid in ids),
                            "fields": field_set, "$top": str(len(ids))},
                ) or []
            except UserInputError as e:
                if isinstance(e, YouTrackPermissionError):
                    raise
                # The composed query was refused as a whole (ADR-069): one
                # unknown ID can do that. Fetch each ID on its own, in
                # parallel, so the rest still come back.
                async def _one(iid):
                    try:
                        return await c.get(f"/api/issues/{iid}", params={"fields": field_set})
                    except UserInputError:
                        return None
                return [d for d in await bounded_map(_one, ids, limit=READ_CONCURRENCY)
                        if isinstance(d, dict)]

        # Each ID goes to the instance that has its project (ADR-070): a key
        # from another instance used to come back "missing". A key present
        # on several instances is tried on each in turn, the asked-for (or
        # default) instance first.
        owners = await _owners_by_key(resolver, client, valid)
        by_id: dict[str, dict] = {}
        where: dict[str, tuple[str, str]] = {}
        pending = list(valid)
        for round_ in range(max((len(o) for o in owners.values()), default=0)):
            groups: dict[int, tuple[str, object, list[str]]] = {}
            for iid in pending:
                opts = owners[iid]
                if round_ < len(opts):
                    name, c = opts[round_]
                    groups.setdefault(id(c), (name, c, []))[2].append(iid)
            results = await bounded_map(lambda g: _fetch_batch(g[1], g[2]), list(groups.values()))
            for (name, c, _), items in zip(groups.values(), results):
                for item in items:
                    if isinstance(item, dict) and item.get("idReadable"):
                        key = item["idReadable"].upper()
                        by_id.setdefault(key, item)
                        where.setdefault(key, (name, c.base_url.rstrip("/")))
            pending = [i for i in pending if i.upper() not in by_id]
            if not pending:
                break

        data = [by_id[i.upper()] for i in id_list if i.upper() in by_id]  # input order
        multi = len({n for n, _ in where.values()}) > 1 or any(
            n and n != _default_name(resolver) for n, _ in where.values())

        def _locate(item: dict) -> dict:
            name, base = where.get((item.get("idReadable") or "").upper(), ("", client.base_url.rstrip("/")))
            out = {"url": f"{base}/issue/{item.get('idReadable')}"}
            if multi and name:
                out["instance"] = name
            return out

        def _missing_item(iid: str) -> dict:
            return {"id": iid, "error": "not found or no access"
                    if _ISSUE_ID_RE.fullmatch(iid) else "not an issue ID"}

        if format == "json":
            if fields:
                # Power override: raw objects, plus url and per-ID misses.
                out = []
                for iid in id_list:
                    item = by_id.get(iid.upper())
                    if item is None:
                        out.append(_missing_item(iid))
                    else:
                        out.append({**item, **_locate(item)})
                return json.dumps(out, indent=2, ensure_ascii=False)
            more = "get_issue for the full text"
            out = []
            for iid in id_list:
                item = by_id.get(iid.upper())
                if item is None:
                    out.append(_missing_item(iid))
                    continue
                n = normalize_issue(item, include_comments=include_comments)
                n.update(_locate(item))
                n["description"] = clip_text(n.get("description") or "", description_chars, more)
                for c in n.get("comments") or []:
                    c["text"] = clip_text(c.get("text") or "", description_chars, more)
                out.append(n)
            return json.dumps(out, indent=2, ensure_ascii=False)

        # report (compact): one line per issue + a count header.
        lines = [f"## {len(data)} of {len(id_list)} issues fetched"]
        if len(data) < len(id_list):
            missing = [i for i in id_list if i.upper() not in by_id]
            lines.append(f"_Missing (not found or access denied): {', '.join(missing)}_")
        lines.append("")
        lines.append(format_issue_list(data))
        return compact_lines(lines)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False,
        idempotentHint=False, openWorldHint=True))
    async def create_issue(
        project: str, summary: str, description: str = "", product: str = "",
        command: str = "",
        instance: str = "",
    ) -> str:
        """Create a new issue in a YouTrack project.

        Use `command` to set required custom fields at creation time.

        Args:
            project: Project short name
            summary: Issue title
            description: Issue description (markdown)
            product: Product custom field (optional)
            command: YouTrack command for custom fields (e.g. 'Type Task Subsystem {Admin Console}')
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance)
        project_id = await client.resolve_project_id(project)
        if not project_id:
            return f"Project '{project}' not found."

        json_body: dict = {
            "project": {"id": project_id},
            "summary": summary,
            "description": description,
        }

        # Product is always a separate command (multi-word values).
        # The user command goes through commands.apply_field_commands:
        # whole-bare first, then field-aware split, then rejoin (ADR-019/021).
        product_cmd = f"Product {product}" if product else ""
        failed_commands: list[str] = []
        # Field list fetched at most once, shared by the direct + draft paths.
        field_names = make_field_names_getter(client, project_id)

        async def _apply_commands(target_id: str, *, use_internal_id: bool = False):
            issue_ref = {"id": target_id} if use_internal_id else {"idReadable": target_id}
            if product_cmd:
                try:
                    await client.post(
                        "/api/commands",
                        json={"query": product_cmd, "issues": [issue_ref]},
                    )
                except (httpx.HTTPStatusError, ValueError) as e:
                    failed_commands.append(f"`{product_cmd}`: {cmd_error_text(e)}")
            if command:
                failed_commands.extend(
                    await apply_field_commands(client, issue_ref, command, field_names)
                )

        try:
            # fields= is mandatory: YT's default POST serialization is ONLY
            # {$type, id} — without it idReadable is absent, the tool reports
            # "Created: **?**" and follow-up commands target idReadable "?"
            # (the draft-publish response was fixed for exactly this long ago;
            # the direct path had been missed — Q16, ADR-042).
            data = await client.post(
                "/api/issues?fields=idReadable,summary", json=json_body,
            )
            issue_id = (data.get("idReadable") or "?")
            await _apply_commands(issue_id)
        except YouTrackPermissionError as perm:
            # No Create Issue permission (client maps 401/403 to this, clean
            # and URL-free). Do NOT fall into the draft path — that would
            # leave an orphaned draft behind.
            return (
                f"**Could not create issue:** insufficient permissions to "
                f"create issues in project **{project}** (HTTP {perm.status_code}). "
                f"Ask a YouTrack admin to grant the Create Issue permission."
            )
        except httpx.HTTPStatusError as perm_err:
            # Defense-in-depth for a directly-raised httpx error (e.g. a
            # transport that bypasses client._handle_error); 5xx re-raises.
            code = perm_err.response.status_code
            if code in (401, 403):
                return (
                    f"**Could not create issue:** insufficient permissions to "
                    f"create issues in project **{project}** (HTTP {code}). "
                    f"Ask a YouTrack admin to grant the Create Issue permission."
                )
            raise
        except ValueError as e:
            if "required" not in str(e).lower() or not (command or product_cmd):
                raise
            # Required field missing — create as draft, apply commands, publish
            draft = await client.post(
                "/api/users/me/drafts", json=json_body,
            )
            draft_id = draft.get("id", "")
            if not draft_id:
                raise
            await _apply_commands(draft_id, use_internal_id=True)
            # Publish draft as a real issue (empty body — use draft's data)
            try:
                data = await client.post(
                    f"/api/issues?draftId={draft_id}&fields=idReadable,summary",
                    json={},
                )
                issue_id = (data.get("idReadable") or "?")
            except (httpx.HTTPStatusError, ValueError) as pub_err:
                # Publish failed — discard the draft (best-effort) so failed
                # attempts don't accumulate orphans in the user's drafts
                # list, then fetch required fields to help the LLM.
                try:
                    await client.delete(f"/api/users/me/drafts/{draft_id}")
                except Exception:
                    pass
                req_info = await _get_required_fields_info(client, project_id, project)
                return (
                    f"**Could not create issue:** {_cmd_error_text(pub_err)}\n\n"
                    + (f"**Failed commands:** {'; '.join(failed_commands)}\n" if failed_commands else "")
                    + (f"\n{req_info}" if req_info else "")
                    + "\nCreate the issue manually or adjust the command."
                )

        parts = [f"Created: **{issue_id}** — {data.get('summary', '')}"]
        if product:
            parts.append(f"**Product:** {product}")
        if command:
            parts.append(f"**Fields:** {command}")
        if failed_commands:
            parts.append(f"\n**Could not set:** {'; '.join(failed_commands)}")
            parts.append("Set these fields manually in YouTrack.")
        return " | ".join(parts[:3]) + ("".join(parts[3:]) if len(parts) > 3 else "")

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def update_issue(
        issue_id: str,
        summary: str = "",
        description: str = "",
        state: str = "",
        assignee: str = "",
        product: str = "",
        add_tag: str = "",
        remove_tag: str = "",
        command: str = "",
        instance: str = "",
    ) -> str:
        """Update fields of a YouTrack issue. Returns previous values for rollback.

        Args:
            issue_id: Issue ID or URL
            summary: New title (empty = keep)
            description: New description (empty = keep)
            state: New state name (empty = keep)
            assignee: New assignee (empty = keep)
            product: Product field (empty = keep)
            add_tag: Tag to add (empty = skip)
            remove_tag: Tag to remove (empty = skip)
            command: YouTrack command for any field (e.g. 'Priority High Type Bug')
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        has_changes = (
            summary or description or state or assignee
            or product or add_tag or remove_tag or command
        )
        if not has_changes:
            return "Nothing to update — provide at least one field or command."

        # Snapshot before changes for rollback
        before = await client.get(
            f"/api/issues/{issue_id}",
            params={
                "fields": "idReadable,summary,description,"
                "state(name),assignee(name),tags(name),"
                "customFields(name,value(name,login))",
            },
        )

        old_summary = (before.get("summary") or "?")
        old_description = before.get("description") or ""
        old_state = _resolve_state(before)
        old_assignee = _resolve_assignee(before)
        old_tags = [(t.get("name") or "") for t in before.get("tags", [])]

        # Collect old custom field values for rollback info
        old_fields: dict[str, str] = {}
        for cf in before.get("customFields", []):
            cf_name = (cf.get("name") or "")
            cf_value = cf.get("value")
            if cf_value is None:
                old_fields[cf_name] = "(empty)"
            elif isinstance(cf_value, list):
                old_fields[cf_name] = ", ".join(
                    v.get("name", (v.get("login") or "?")) for v in cf_value
                )
            elif isinstance(cf_value, dict):
                old_fields[cf_name] = cf_value.get("name", (cf_value.get("login") or "?"))
            else:
                old_fields[cf_name] = str(cf_value)

        # Apply REST API changes (summary, description)
        payload: dict = {}
        if summary:
            payload["summary"] = summary
        if description:
            payload["description"] = description

        if payload:
            await client.post(f"/api/issues/{issue_id}", json=payload)

        # Build command string from explicit params + raw command
        commands = []
        if state:
            commands.append(f"State {state}")
        if assignee:
            commands.append(f"Assignee {await _assignee_login(client, assignee)}")
        if product:
            commands.append(f"Product {product}")
        if add_tag:
            commands.append(f"tag {add_tag}")
        if remove_tag:
            commands.append(f"untag {remove_tag}")
        if command:
            commands.append(command)

        failed_cmds: list[str] = []
        if commands:
            try:
                await client.execute_command(issue_id, " ".join(commands))
            except (httpx.HTTPStatusError, ValueError):
                # The joined multi-field command can fail to parse as one
                # string (multi-word values) or die on a single restricted
                # field. Retry each part separately so one bad field no
                # longer aborts the whole update with a raw error; the user
                # `command` part gets the full whole→split→rejoin treatment.
                issue_ref = {"idReadable": issue_id}
                project_short = issue_id.rsplit("-", 1)[0]

                async def _names() -> list[str]:
                    pid = await client.resolve_project_id(project_short)
                    return await get_project_field_names(client, pid) if pid else []

                for part in commands:
                    if command and part == command:
                        failed_cmds.extend(
                            await apply_field_commands(client, issue_ref, part, _names)
                        )
                        continue
                    try:
                        await client.post(
                            "/api/commands",
                            json={"query": strip_braces(part), "issues": [issue_ref]},
                        )
                    except (httpx.HTTPStatusError, ValueError) as e:
                        failed_cmds.append(f"`{part}`: {cmd_error_text(e)}")

        # Fetch updated state
        after = await client.get(
            f"/api/issues/{issue_id}",
            params={
                "fields": "idReadable,summary,state(name),assignee(name),"
                "customFields(name,value(name,login)),tags(name)",
            },
        )
        new_state = _resolve_state(after)
        new_assignee = _resolve_assignee(after)
        new_tags = [(t.get("name") or "") for t in after.get("tags", [])]

        # Build response with changes + rollback info
        parts = [
            f"Updated: **{after.get('idReadable', '?')}** — {after.get('summary', '')}"
        ]

        # Show what changed
        changes = []
        if summary and summary != old_summary:
            changes.append(f"**Summary:** {old_summary} → {summary}")
        if description and description != old_description:
            changes.append(
                f"**Description:** updated "
                f"({len(old_description)} → {len(description)} chars)"
            )
        if new_state != old_state:
            changes.append(f"**State:** {old_state} → {new_state}")
        if new_assignee != old_assignee:
            changes.append(f"**Assignee:** {old_assignee} → {new_assignee}")
        # Set-compare: YT can return tags in a different order — order alone
        # is not a change.
        if sorted(new_tags) != sorted(old_tags):
            changes.append(f"**Tags:** {', '.join(old_tags) or '(none)'} → {', '.join(new_tags) or '(none)'}")

        # Check custom fields for changes
        for cf in after.get("customFields", []):
            cf_name = (cf.get("name") or "")
            cf_value = cf.get("value")
            if cf_value is None:
                new_val = "(empty)"
            elif isinstance(cf_value, list):
                new_val = ", ".join(
                    v.get("name", (v.get("login") or "?")) for v in cf_value
                )
            elif isinstance(cf_value, dict):
                new_val = cf_value.get("name", (cf_value.get("login") or "?"))
            else:
                new_val = str(cf_value)
            old_val = old_fields.get(cf_name, "(empty)")
            if new_val != old_val:
                changes.append(f"**{cf_name}:** {old_val} → {new_val}")

        if changes:
            parts.append("")
            parts.extend(changes)
        else:
            parts.append("No field changes detected.")

        if failed_cmds:
            parts.append("")
            parts.append(f"**Could not apply:** {'; '.join(failed_cmds)}")

        # Rollback instructions — only for fields that actually changed.
        # Gating on the *parameter* instead printed a restore hint for a write
        # that was rejected (e.g. an unresolvable assignee), next to "No field
        # changes detected": the hint then named the current value and read as
        # if the tool were about to write something.
        rollback_parts = []
        if summary and (after.get("summary") or "") != old_summary:
            rollback_parts.append(f"summary=\"{old_summary}\"")
        if state and new_state != old_state:
            rollback_parts.append(f"state=\"{old_state}\"")
        if assignee and new_assignee != old_assignee:
            rollback_parts.append(f"assignee=\"{old_assignee}\"")
        if description and description != old_description:
            rollback_parts.append("(previous description: restore via `rollback_issue` with the activity ID)")
        if command and changes:
            rollback_parts.append(f"(use `rollback_issue` with activity ID for command fields)")

        if rollback_parts:
            parts.append("")
            parts.append(f"To restore: `update_issue({issue_id}, {', '.join(rollback_parts)})`")

        return compact_lines(parts)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def transition_issue(
        issue_id: str,
        state: str,
        set_fields: str = "",
        instance: str = "",
    ) -> str:
        """Change an issue's State, gate-aware: set required fields first, then
        transition, and report the exact workflow rule if it still blocks.

        YouTrack workflow scripts often gate transitions ("set Dev Estimation
        before To Do"). A raw update fails one opaque 400 at a time; this tool
        applies `set_fields` field-by-field first (command syntax, e.g.
        'Dev Estimation 2d QA Estimation 1d'), then attempts the state change.
        If a gate still blocks, the blocking rule's own text is returned so
        the caller knows exactly what to supply — nothing is ever invented.

        Args:
            issue_id: Issue ID or URL
            state: Target state name (bare, e.g. 'To Do', 'Ready for QA')
            set_fields: Fields to set before transitioning (command syntax; optional)
            instance: YouTrack instance (optional)
        """
        # Pass the raw issue_id so an issue URL routes to its own instance —
        # every other CRUD tool does this; transition_issue had been the one
        # exception, silently targeting the default instance (ADR-042).
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        try:
            before = await client.get(
                f"/api/issues/{issue_id}",
                params={
                    "fields": "idReadable,summary,project(id),"
                    "customFields(name,value(name))",
                },
            )
        except ValueError as e:
            return f"Could not read {issue_id}: {e}"
        # Projects name their state field differently ("State" on dev boards,
        # "Status" on e.g. HR) — command syntax needs the real field name.
        state_field = "State"
        for cf in before.get("customFields", []):
            if cf.get("name") in ("State", "Status"):
                state_field = cf["name"]
                break
        old_state = _get_custom_field(before, state_field) or _resolve_state(before)
        project_id = (before.get("project") or {}).get("id", "")
        # Internal ids ("87-61285", e.g. drafts) need {"id": ...};
        # readable ids ("PROJ-7") use {"idReadable": ...}.
        internal = issue_id.split("-", 1)[0].isdigit()
        issue_ref = {"id": issue_id} if internal else {"idReadable": issue_id}

        applied: list[str] = []
        failed: list[str] = []
        if set_fields:
            names = await get_project_field_names(client, project_id) if project_id else []
            for clause in split_field_clauses(set_fields, names):
                try:
                    await client.post(
                        "/api/commands",
                        json={"query": clause, "issues": [issue_ref]},
                    )
                    applied.append(clause)
                except (httpx.HTTPStatusError, ValueError) as e:
                    failed.append(f"`{clause}`: {cmd_error_text(e)}")

        state_bare = strip_braces(state).strip()
        parts: list[str] = []
        try:
            await client.post(
                "/api/commands",
                json={"query": f"{state_field} {state_bare}", "issues": [issue_ref]},
            )
        except (httpx.HTTPStatusError, ValueError) as e:
            parts.append(
                f"⛔ **{issue_id}: transition to '{state_bare}' blocked** — "
                f"{_cmd_error_text(e)}"
            )
            parts.append(f"**Current state:** {old_state}")
            if applied:
                parts.append(f"**Fields set:** {'; '.join(applied)}")
            if failed:
                parts.append(f"**Fields NOT set:** {'; '.join(failed)}")
            parts.append(
                "If the message above names a required field, pass it via "
                "`set_fields` (e.g. `set_fields=\"Dev Estimation 2d QA Estimation 1d\"`) "
                "and retry."
            )
            return compact_lines(parts)

        # Verify the state actually changed (workflows can silently no-op).
        try:
            after = await client.get(
                f"/api/issues/{issue_id}",
                params={"fields": "customFields(name,value(name))"},
            )
            new_state = _get_custom_field(after, state_field) or _resolve_state(after)
        except ValueError:
            new_state = state_bare
        parts.append(f"✅ **{issue_id}**: State {old_state} → {new_state}")
        if applied:
            parts.append(f"**Fields set:** {'; '.join(applied)}")
        if failed:
            parts.append(f"**Fields NOT set:** {'; '.join(failed)}")
        if new_state.lower() != state_bare.lower():
            parts.append(
                f"⚠ Requested '{state_bare}' but the issue reads '{new_state}' — "
                "a workflow rule may have redirected the transition."
            )
        return compact_lines(parts)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=True))
    async def delete_issue(issue_id: str, permanent: bool = False, instance: str = "") -> str:
        """Delete a YouTrack issue. Default: soft delete (state Obsolete). permanent=True is irreversible.

        Args:
            issue_id: Issue ID or URL
            permanent: Permanently delete (default: False, soft delete)
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        data = await client.get(
            f"/api/issues/{issue_id}",
            params={
                "fields": "idReadable,summary,state(name),"
                "customFields(name,value(name))",
            },
        )
        summary = (data.get("summary") or "")
        old_state = _resolve_state(data)

        if permanent:
            await client.delete(f"/api/issues/{issue_id}")
            return f"Permanently deleted: **{issue_id}** — {summary}"

        # Some projects name the state field "Status" (transition_issue
        # already handles this) — a hardcoded "State Obsolete" 400s there.
        state_field = "State"
        for cf in data.get("customFields", []) or []:
            if cf.get("name") in ("State", "Status"):
                state_field = cf["name"]
                break
        try:
            await client.execute_command(issue_id, f"{state_field} Obsolete")
        except (httpx.HTTPStatusError, ValueError) as e:
            return (
                f"**Could not soft-delete {issue_id}:** {cmd_error_text(e)}\n"
                f"The project may have no 'Obsolete' value on its "
                f"{state_field} field — use `transition_issue` with a valid "
                f"terminal state, or `permanent=True`."
            )
        return (
            f"Soft-deleted: **{issue_id}** — {summary}\n"
            f"**{state_field}:** {old_state} → Obsolete"
        )

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_issue_links(issue_id: str, instance: str = "") -> str:
        """Get all linked issues for an issue.

        Args:
            issue_id: Issue ID or URL
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        data = await client.get(
            f"/api/issues/{issue_id}",
            params={
                "fields": "idReadable,summary,"
                "links(direction,linkType(name),"
                "issues(idReadable,summary,state(name),"
                "customFields(name,value(name))))",
            },
        )

        links = data.get("links", [])
        if not links:
            return f"No links found for **{issue_id}**."

        # Group by link type + direction
        groups: dict[str, list[str]] = {}
        for link in links:
            link_type = (link.get("linkType") or {}).get("name", "?")
            direction = link.get("direction", "BOTH")
            # Build a label from type + direction
            if direction == "OUTWARD":
                label = link_type
            elif direction == "INWARD":
                label = f"{link_type} (inward)"
            else:
                label = link_type

            for linked in link.get("issues", []):
                ls = linked.get("state")
                if ls and isinstance(ls, dict) and ls.get("name"):
                    linked_state = ls["name"]
                else:
                    linked_state = _get_custom_field(linked, "State") or "?"
                line = (
                    f"- {linked.get('idReadable', '?')} [{linked_state}] "
                    f"{linked.get('summary', '')}"
                )
                groups.setdefault(label, []).append(line)

        parts = [f"## Links for {data.get('idReadable', issue_id)}"]
        for label, items in groups.items():
            parts.append(f"\n### {label}")
            parts.extend(items)

        return compact_lines(parts)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def add_issue_link(
        issue_id: str,
        target_id: str,
        link_type: str = "Relates",
        instance: str = "",
    ) -> str:
        """Link two issues together.

        Args:
            issue_id: Source issue ID or URL
            target_id: Target issue ID or URL
            link_type: Relation type (default: 'Relates')
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        target_id = parse_issue_id(target_id)
        command = f"{link_type} {target_id}"
        await client.execute_command(issue_id, command)
        return f"Linked **{issue_id}** → **{target_id}** ({link_type})"

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=True))
    async def remove_issue_link(
        issue_id: str,
        target_id: str,
        link_type: str = "Relates",
        instance: str = "",
    ) -> str:
        """Remove a link between two issues.

        Args:
            issue_id: Source issue ID or URL
            target_id: Target issue ID or URL
            link_type: Relation type to remove (default: 'Relates')
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance, issue_id)
        issue_id = parse_issue_id(issue_id)
        target_id = parse_issue_id(target_id)
        command = f"remove {link_type} {target_id}"
        await client.execute_command(issue_id, command)
        return f"Unlinked **{issue_id}** → **{target_id}** ({link_type})"

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def poll_changes(
        query: str = "",
        since_minutes: int = 5,
        max_results: int = 50,
        instance: str = "",
    ) -> str:
        """Poll for recently changed issues within the last N minutes.

        Args:
            query: YouTrack query filter (optional)
            since_minutes: Minutes to look back (default: 5)
            max_results: Max results (default: 50)
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance)

        since_ts = int((datetime.now(tz=timezone.utc).timestamp() - since_minutes * 60) * 1000)

        # Fetch issues and filter by updated timestamp client-side
        # (avoids YouTrack query syntax compatibility issues)
        full_query = query if query else "#Unresolved"

        data = await client.get(
            "/api/issues",
            params={
                "query": full_query,
                "fields": "idReadable,summary,state(name),assignee(name),"
                "customFields(name,value(name)),updated",
                "$top": "200",
            },
        )

        # Filter to issues updated since the cutoff
        data = [i for i in data if i.get("updated", 0) >= since_ts]
        data = data[:max_results]

        if not data:
            return f"No changes in the last {since_minutes} minutes."

        lines = [
            f"## Changes in the last {since_minutes} minutes",
            f"**Query:** `{full_query}`",
            f"**Issues changed:** {len(data)}",
            "",
        ]

        for issue in data:
            issue_id = (issue.get("idReadable") or "?")
            summary = (issue.get("summary") or "?")
            state = _resolve_state(issue)
            assignee = _resolve_assignee(issue)
            updated_ms = issue.get("updated")
            updated_str = ""
            if updated_ms:
                updated_str = datetime.fromtimestamp(
                    updated_ms / 1000, tz=timezone.utc
                ).strftime("%H:%M UTC")

            lines.append(
                f"- **{issue_id}** [{state}] {summary} → {assignee} ({updated_str})"
            )

        if len(data) >= max_results:
            lines.append(f"\n*Showing first {max_results}, more may exist.*")

        return compact_lines(lines)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def count_issues(query: str, instance: str = "") -> str:
        """Count issues matching a YouTrack query.

        `visible to: login` counts only issues restricted to that user or
        group, not every issue they can read; who_can_read checks access.

        Args:
            query: YouTrack search query
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance)
        # The count endpoint returns the exact number without downloading
        # the issues (ADR-068). It may still be counting, or be missing on
        # an old server: then fall back to listing, capped at 500.
        try:
            exact = await lookups.count_issues(client, query)
        except UserInputError as e:
            # A bad query or a permission error is the caller's to fix; a
            # 404 means a server without the endpoint, so list instead.
            if "not found error (404)" not in str(e):
                raise
            exact = None
        except (httpx.HTTPError, ValueError):
            exact = None
        if exact is not None:
            return f"**{exact}** issues match query: `{query}`" + visible_to_note(query, exact)
        data = await client.get(
            "/api/issues",
            params={
                "query": query,
                "fields": "idReadable",
                "$top": "500",
            },
        )
        count = len(data)
        suffix = "+" if count >= 500 else ""
        return f"**{count}{suffix}** issues match query: `{query}`" + visible_to_note(query, count)
