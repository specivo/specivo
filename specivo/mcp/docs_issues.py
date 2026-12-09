"""The issues part of the agent setup guide (``specivo.mcp.docs``): creating, estimating, scheduling, sub-issues."""

from __future__ import annotations

#: The guide's workflows for issues: create, estimates, dates and the reschedule preview, the agenda, sub-issues.
ISSUE_WORKFLOWS = """### Create an issue
1. `specivo_list_lookups()` -- get tracker_id, priority_id
2. `specivo_list_members(project_key)` -- get assigned_to_id
3. `specivo_create_issue(project_key, tracker_id, subject, ...)`

### Estimates and spent hours
Issues have three built-in estimates, in decimal hours (1.5 = 1 h 30 min): `estimated_hours`,
`original_estimate_hours` and `remaining_estimate_hours` on `specivo_create_issue` and
`specivo_update_issue` (0 clears one; each is set only as given, the original estimate is not
filled from `estimated_hours`). Use them, never a metadata key, for estimates.
- `specivo_show_issue` shows the estimates and `Spent hours:` (people's logged time, as the issue
  page's "Time logged"; not agent-logged entries or measured agent time).
- `specivo_list_version_issues`, `specivo_list_sprint_issues` (with `fields` default or full) and
  `specivo_list_issues` end each issue line with `[hours: est 4h, orig 4h, rem 2h, spent 1.5h]` and add
  a `Hours (N issues): ...` total of the whole listing under the header, so "how many hours is this
  release" is one call.

### Reschedule with a preview
Dates are plain calendar dates (`YYYY-MM-DD`). `specivo_update_issue(issue_ref, due_date="2026-12-08")`
changes only that issue (`""` clears a date); when its dates now break a `precedes` relation the answer
has a `Schedule conflicts:` line. To move the issues that follow it as well:
1. `specivo_reschedule(issue_ref, due_date="2026-12-08")` -- a dry run: each move as
   `ACME-14 2026-12-06..2026-12-10 -> 2026-12-09..2026-12-13 (follows ACME-12, delay 0)`, what blocks
   it, the conflicts left and a `plan_token`. Nothing changes. A follower whose dates depend on issues
   you may not see is `may move: ACME-16` (no dates); `hidden:` says such issues follow. Followers keep their duration;
   `mode="shift"` moves them by the same days instead of only when they would overlap.
2. `specivo_reschedule(issue_ref, due_date="2026-12-08", dry_run=false, plan_token="...")` -- applies
   exactly that plan. All or nothing: anything `blocked`, or a hidden issue that would have to move,
   refuses it (`cascade_blocked`);
   dates changed meanwhile refuse it (`plan_changed`): run the dry run again.

### Agenda: what is due and what is at risk
1. `specivo_agenda()` -- your next 7 days by day, in your time zone: issues due (`due`) or starting
   (`start`), versions, sprints and recurring tasks not generated yet (`recur`), meetings you take part in
   (`10:00-10:45 meeting:ACME/12 Weekly sync (Asia/Bangkok)`, times in your zone), then `Overdue (N): ...`.
2. `specivo_agenda(scope="project:ACME", since="2026-12-01", until="2026-12-31")` -- a project's month;
   `scope="user:<login>"` reads a colleague's (only what you may see). `kinds=["issue_due"]` narrows it,
   `format="json"` gives refs, URLs and markers to pass on (e.g. to `specivo_context_pack`).
3. Markers: `!overdue`, and at risk: `!due_after_version(1.4.0: 2026-12-01)`, `!due_after_sprint(...)`,
   `!starts_before_predecessor_ends(ACME-12 due ...)` (fix with `specivo_reschedule`), `!version_overdue`.

### Sub-issues (parent and children)
- `specivo_create_issue(..., parent_ref="ACME-12")` -- create a child of `ACME-12`
- `specivo_update_issue(issue_ref, parent_ref="ACME-7")` -- re-parent; `parent_ref=""` makes it top-level;
  omit `parent_ref` to leave the parent alone
- `specivo_list_issues(project_key, parent_ref="ACME-12")` -- the direct children
- Use a parent for "part of" structure, not a `relates` relation. Cycles and the depth limit are refused
  with an error and nothing changes."""
