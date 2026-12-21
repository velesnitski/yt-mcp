# 080 — `who_can_read`, the `visible to:` hint, and batch ID errors

## Context

- **Access questions had no tool.** "Can this user read this issue?"
  needs the user's roles in the issue's project and the issue's own
  visibility. Role assignments have a shape that is easy to get wrong
  (Q19): the project is in `scope(project(id))`, a permission's key is its
  `id`, and reading them needs Update Project. A caller that asks for
  fields that do not exist gets "no access" for everyone.
- **`visible to:` reads like an access check.** It matches only issues
  with an explicit visibility restriction, so on an unrestricted issue it
  returns nothing, even for a user who can read it.
- **Batch queries fail on one unknown ID (Q18).** A query such as
  `#A or #B`, or `issue id: A, B`, is refused as a whole with "Can't parse
  search query" when any ID does not exist. That was the root cause behind
  ADR-069's report of a 400 on a valid-looking ID list. It is not a
  keyword clash: quoting the IDs changes nothing. The per-ID fallback from
  ADR-069 already handles it.

## Decision

- **`who_can_read(issue_id, login)`**, read-only. It answers yes, no or
  unknown, with the role, how it is held (direct, a group, the project
  team), its scope and the reason.
  - A role at global or organization scope counts: it covers every
    project.
  - An empty permission list in the answer trusts the query's
    `permission:` filter.
  - A 403 on roles answers "unknown", never "no".
  - On a limited issue, the user must be listed. If the issue is limited
    to groups and the user is not listed, the answer is "unknown": group
    membership is not checked.
  - The decision is a pure function (`read_access`); the tool only
    fetches.
- **`visible to:`** is explained in the `search_issues` and
  `count_issues` docstrings. An empty result for such a query adds a hint
  that points to `who_can_read`.
- **Q18 and Q19** are in the quirk registry. The parse-error hint names
  unknown IDs as a cause. `verify_contract.py` probes both: a batch with
  an unknown ID must stay rejected, and `assignedRoles` must accept
  `contract.ROLE_FIELDS`.

## Consequences

- One call answers an access question that used to take log reading.
- Group-limited issues stay "unknown" until a group-membership read is
  worth its cost.
- Tests: `tests/test_who_can_read.py`, with invented keys and IDs only.
