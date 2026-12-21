"""The issue workflows of the agent setup guide (``specivo.mcp.docs``): start, plan, record, finish."""

from __future__ import annotations

#: Start work, find context, record a plan, after committing, finish: the steps every agent repeats.
WORK_WORKFLOWS = """### Start work on an issue
1. `specivo_context_pack(ref)` -- what to read first (specs, decisions, related issues, people), ranked,
   with excerpts, within `budget_tokens`.
2. `specivo_update_issue(issue_ref, status_id=<In Progress>, assigned_to_id=<you>)` (an active status; ids from
   `specivo_list_lookups` and `specivo_whoami`). This marks the issue your agent session works on:
   reporter usage and measured agent time are filed under it. Mark each issue when you start it, also
   a sub-issue. Do not start `specivo_timer` just to mark an issue: there is one timer per person, so
   parallel agents would stop each other's.

### Find context
- `specivo_search(query, project_key)` -- issues, comments and pages (hybrid by default; an issue key
  finds the issue and what mentions it; `expand=1` adds each top hit's links). Use
  `project_keys=["ACME", "OPS"]` to search several projects.
- `specivo_show_issue(issue_ref)` and `specivo_read_wiki(project_key, slug)` -- with `metadata_only=true`
  for the fields and links without the body, `search=` for one section; then
  `specivo_list_comments(issue_ref)` when `Comments: N` > 0.
- `specivo_get_links(ref)` -- the link graph: backlinks, a second hop, everything in a release, tag or
  component (`version:ACME/1.2`), the path between two items (`to=`), filters, `format="compact"`.
- `specivo_resolve_refs(refs)` -- before you cite refs in an answer: still visible, current ref, url.

### Record a plan
A planned order lives in relations, not in text, so the timeline, cascades and at-risk markers see it:
1. A parent issue for the package, its steps as children (`parent_ref`).
2. `specivo_add_relation(issue_ref="ACME-1", other_ref="ACME-2", relation_type="precedes")` for each
   step that must come first (`blocks` when one cannot start before the other is done).
3. On the plan's wiki page: `specivo_link(op="add", ref="wiki:ACME/<slug>", other_ref="ACME-1",
   link_type="documents")` for each issue. A numbered list or a Mermaid chart on the page is a picture
   for people, not the record.
4. When the order changes, change the relations (`specivo_remove_relation`, `specivo_add_relation`).

### After committing
`specivo_metadata(ref="ACME-12", key="commits", op="append", value="<full sha>")`, and the branch under
`branches` (`specivo_list_metadata_schemas` shows the keys a project has). Commit hashes, branch names and
PR links go into metadata, never into the description or a comment.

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
