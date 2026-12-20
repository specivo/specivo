"""The issue workflows of the agent setup guide (``specivo.mcp.docs``): context, finish, create."""

from __future__ import annotations

#: Find context, finish, create issues: the steps every agent repeats.
WORK_WORKFLOWS = """### Find context
- `specivo_context_pack(ref)` -- call it first: what to read for an issue, page or decision (specs,
  decisions, related issues, people), ranked, with excerpts, within `budget_tokens`.
- `specivo_search(query, project_key)` -- issues, comments and pages (hybrid by default; an issue key
  finds the issue and what mentions it; `expand=1` adds each top hit's links).
- `specivo_show_issue(issue_ref)` and `specivo_read_wiki(project_key, slug)` -- with `metadata_only=true`
  for the fields and links without the body, `search=` for one section; then
  `specivo_list_comments(issue_ref)` when `Comments: N` > 0.
- `specivo_get_links(ref)` -- the link graph: backlinks, a second hop, everything in a release, tag or
  component (`version:ACME/1.2`), the path between two items (`to=`), filters, `format="compact"`.
- `specivo_resolve_refs(refs)` -- before you cite refs in an answer: still visible, current ref, url.

### Finish
1. `specivo_update_issue(issue_ref, status_id=<Resolved>, done_ratio=100, notes="what shipped, how to check")`.
2. Time: when the ai-usage reporter measures your sessions, log nothing (see "Time").

### Create issues
1. `specivo_list_lookups()` (tracker, status, priority ids) and `specivo_list_members(project_key)`.
2. `specivo_create_issue(project_key, tracker_id, subject, ..., parent_ref=, tags=[...], metadata={...})`.
- Estimates are the built-in `estimated_hours`, `original_estimate_hours`, `remaining_estimate_hours`
  (decimal hours), never a metadata key.
- Dates: `specivo_update_issue(due_date=...)` moves one issue; `specivo_reschedule(issue_ref, due_date=...)`
  previews moving its `precedes` followers too (`dry_run=false` with the `plan_token` applies it).
  `specivo_agenda()` lists what is due and at risk.
- Lists: `specivo_list_issues` filters by `assignee` (`me`, `none`), `tag`, `release`, `parent_ref` and
  `metadata_filters=["key=value"]`; follow `Next page: cursor=...` for long lists."""
