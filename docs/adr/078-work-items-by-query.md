# 078 — Work items by query; argument errors stay out of error reports

## Context

A client called `get_work_items` with a `query` and a `since` date and no
`issue_id`. It wanted the time logged on every issue matching a query.

- **No tool did that.** `get_work_items` reads one issue.
  `monthly_time_report_by_user` takes projects and a calendar month.
  `user_time_summary` takes one user.
- **The failure reached error reporting.** The MCP framework validates tool
  arguments before the tool runs. A missing argument is the caller's
  mistake, but it was reported as an error of the server.

## Decision

- **`get_work_items` takes `query` as an alternative to `issue_id`.**
  Exactly one of them is required; otherwise the tool says so.
  - With a query it reads the top-level work-items endpoint, filtered by
    the issue query and `since`/`until` on the server side. This is the
    same paged read the time reports use, with the same cap.
  - It returns logged time per issue, largest first, with the number of
    entries and who logged them, and the total.
  - The single-issue mode is unchanged.
- **Tool-argument validation counts as caller input.** An error whose
  message is the framework's "validation error for <tool>Arguments" is
  dropped from error reporting, with or without the exception attached.
  Other validation errors are still reported.
- The duration formatting in `get_work_items` now uses the shared helper.

## Consequences

- "Time on project X since date Y" is one call.
- Error reports no longer carry argument mistakes made by callers.
- Tests in `tests/test_work_items_query.py` cover both modes, the argument
  rule, date validation and the filter. Each was checked against a mutant
  of the code it guards.
