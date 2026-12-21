import json

from mcp.types import ToolAnnotations
from yt_mcp.contract import READ_ISSUE, ROLE_FIELDS
from yt_mcp.errors import UserInputError, YouTrackPermissionError
from yt_mcp.formatters import parse_issue_id
from yt_mcp.resolver import InstanceResolver

# ADR-080. `holder:` in the roles query includes group and project-team
# roles; the shapes are in contract.py (Q19).
ACCESS_ISSUE_FIELDS = "idReadable,project(id,shortName),visibility($type,permittedUsers(login),permittedGroups(name))"
_HELD = {"User": "direct", "ProjectTeam": "project team"}
_SCOPE = {"GlobalScope": "global", "OrganizationScope": "organization"}


def _grant(roles: list[dict], project_id: str) -> dict | None:
    """The first role that grants Read Issue in this project. A role at
    global or organization scope covers every project; an empty permission
    list means the query's `permission:` filter already vouched for it."""
    for r in roles:
        perms = {p.get("id") for p in (r.get("role") or {}).get("permissions") or []}
        scope = r.get("scope") or {}
        if perms and READ_ISSUE not in perms:
            continue
        if scope.get("$type") == "ProjectScope" and (scope.get("project") or {}).get("id") != project_id:
            continue
        return r
    return None


def read_access(issue: dict, login: str, roles: list[dict] | None) -> dict:
    """Can `login` read `issue`? `roles` is the assignedRoles answer, None
    when the token may not read it (403). Pure: the tool fetches, this decides."""
    project = issue.get("project") or {}
    key = project.get("shortName") or "?"
    vis = issue.get("visibility") or {}
    limited, listed, groups = None, True, []
    if vis.get("$type") == "LimitedVisibility":
        users = [u.get("login") or "" for u in vis.get("permittedUsers") or []]
        groups = [g.get("name") or "" for g in vis.get("permittedGroups") or []]
        limited = users + [f"group {g}" for g in groups]
        listed = login.lower() in {u.lower() for u in users}
    out = {"readable": "no", "role": None, "held": None, "scope": None, "limited": limited, "why": ""}

    if not listed and not groups:
        return {**out, "why": f"limited to: {', '.join(limited) or 'nobody'}"}
    if roles is None:
        return {**out, "readable": "unknown",
                "why": f"the token lacks Update Project in {key}, so roles cannot be read"}
    r = _grant(roles, project.get("id"))
    if r is None:
        return {**out, "why": f"no role with Read Issue in {key}"}
    holder = r.get("holder") or {}
    scope_type = (r.get("scope") or {}).get("$type")
    out.update(
        role=(r.get("role") or {}).get("name"),
        held=_HELD.get(holder.get("$type"), f"group {holder.get('name') or '?'}"),
        scope=_SCOPE.get(scope_type, f"project {key}"),
    )
    if not listed:
        return {**out, "readable": "unknown",
                "why": f"limited to: {', '.join(limited)}; group membership not checked"}
    return {**out, "readable": "yes", "why": f"role {out['role']}, {out['held']}, {out['scope']}"}


def register(mcp, resolver: InstanceResolver):

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def who_can_read(issue_id: str, login: str, format: str = "report", instance: str = "") -> str:
        """Can this user read this issue, and why.

        Checks the user's roles in the issue's project (direct, through a
        group or the project team, or global) for the Read Issue permission,
        and the issue's own visibility restriction. `visible to:` in a
        search is not this check: it matches only restricted issues.

        Answers yes / no / unknown with the reason. Reading role assignments
        needs Update Project on the token; without it the answer is
        "unknown", never "no".

        Args:
            issue_id: Issue ID or URL (PROJ-123).
            login: The user's login (search_users finds it).
            format: "report" (default, one line) or "json"
                (readable, role, held, scope, limited, why).
            instance: YouTrack instance (optional).
        """
        iid = parse_issue_id(issue_id)
        client = resolver.resolve(instance, iid)
        issue = await client.get(f"/api/issues/{iid}", params={"fields": ACCESS_ISSUE_FIELDS})
        users = await client.get("/api/users", params={"query": login, "fields": "id,login", "$top": "50"}) or []
        user = next((u for u in users if (u.get("login") or "").lower() == login.lower()), None)
        if user is None:
            raise UserInputError(f"No user with login '{login}'; search_users finds logins.")
        try:
            roles = await client.get("/api/assignedRoles", params={
                "query": f"scope:{(issue.get('project') or {}).get('id')} holder:{user['id']} permission:{READ_ISSUE}",
                "fields": ROLE_FIELDS, "$top": "100"}) or []
        except YouTrackPermissionError:
            roles = None
        ans = read_access(issue, login, roles)
        if format == "json":
            return json.dumps({"issue": issue.get("idReadable") or iid, "login": login, **ans},
                              ensure_ascii=False)
        return f"**{issue.get('idReadable') or iid}** · @{login} · readable: **{ans['readable']}** — {ans['why']}"

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_current_user(format: str = "report", instance: str = "") -> str:
        """Get the currently authenticated YouTrack user.

        `format="json"` returns a structured dict including `instance_url`
        for downstream consumers building issue hyperlinks (e.g. email
        reports). `format="report"` (default) preserves the chat-friendly
        markdown view.

        Args:
            format: "report" (default, markdown) or "json" (structured).
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance)
        data = await client.get(
            "/api/users/me",
            params={"fields": "id,login,fullName,email,online,banned,avatarUrl"},
        )

        if format == "json":
            return json.dumps({
                "id": data.get("id"),
                "login": data.get("login"),
                "name": data.get("fullName"),
                "email": data.get("email"),
                "online": bool(data.get("online")),
                "banned": bool(data.get("banned")),
                "avatar_url": data.get("avatarUrl"),
                "instance_url": client.base_url,
            }, indent=2, ensure_ascii=False)

        status = ""
        if data.get("banned"):
            status = " (BANNED)"
        elif data.get("online"):
            status = " (online)"

        parts = [
            f"## Current user",
            f"**Name:** {data.get('fullName', '?')}",
            f"**Login:** {data.get('login', '?')}",
        ]
        if data.get("email"):
            parts.append(f"**Email:** {data['email']}")
        parts.append(f"**ID:** {data.get('id', '?')}{status}")
        parts.append(f"**Instance:** {client.base_url}")
        return "\n".join(parts)

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def get_instance_url(format: str = "report", instance: str = "") -> str:
        """Return the base URL of the configured YouTrack instance.

        Cheap, no-auth-state probe — useful for downstream renderers (email
        templates, dashboards) that need `<base>/issue/<ID>` links without
        making a who-am-I call.

        Args:
            format: "report" (default plain text) or "json" ({"base_url": "..."}).
            instance: YouTrack instance (optional).
        """
        client = resolver.resolve(instance)
        if format == "json":
            return json.dumps({"base_url": client.base_url}, ensure_ascii=False)
        return client.base_url

    @mcp.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=True))
    async def search_users(query: str, max_results: int = 20, instance: str = "") -> str:
        """Search YouTrack users by name or login.

        Args:
            query: Search string
            max_results: Max results (default: 20)
            instance: YouTrack instance (optional)
        """
        client = resolver.resolve(instance)
        users = await client.get(
            "/api/users",
            params={
                "query": query,
                "fields": "id,login,fullName,email,online,banned",
                "$top": str(max_results),
            },
        )

        if not users:
            return f"No users found matching '{query}'."

        lines = [f"**Found: {len(users)} users**", ""]
        for u in users:
            status = ""
            if u.get("banned"):
                status = " [BANNED]"
            name = (u.get("fullName") or "?")
            login = (u.get("login") or "?")
            email = u.get("email", "")
            email_str = f" ({email})" if email else ""
            lines.append(f"- **{name}** @{login}{email_str}{status}")
        return "\n".join(lines)
