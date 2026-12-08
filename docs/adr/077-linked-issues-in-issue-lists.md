# 077 — Linked issues in issue lists

## Context

A status check usually runs through `search_issues`. Its field set had no
links, so a list said nothing about dependencies, subtasks or duplicates.
Only `get_issue` and `get_issues` showed them. A caller had to fetch every
issue again to see what it waited on.

The link rendering also existed twice in `format_issue_detail`, once per
output mode.

## Decision

- **One field set for lists.** `LIST_FIELDS` in `formatters.py` is used by
  `search_issues` and `run_saved_search`. It adds links with the linked
  issue's ID and state.
  - The state is read through `customFields`, because YouTrack ignores
    `state(name)` on a linked issue (`contract.linked_state`).
  - The linked summary is left out to keep list lines short.
- **One line per issue, only when it has links:**
  `↳ links: Depend(OUTWARD):PROJ-12[Open], Subtask(INWARD):PROJ-9[Done]`.
  At most five are shown; the rest are counted (`+N more`).
- **One renderer.** `link_tokens()` gives that short form. The list and the
  compact detail both use it, and the full report walks the same
  `_iter_links()`. An empty state no longer prints as `[]`.
- No new parameter and no extra request: the links come in the same call.

## Consequences

- A status list shows what each issue depends on and what waits on it.
- Issues without links render exactly as before.
- `format_issue_list` renders links only when the data carries them, so
  other callers are unchanged.
- Tests in `tests/test_list_links.py` cover both output modes, the cap,
  empty and null links, and the field set each list tool requests. Each was
  checked against a mutant of the code it guards.
