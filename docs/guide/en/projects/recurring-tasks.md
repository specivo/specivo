---
description: Recurring tasks in Specivo — patterns that automatically generate issues on a schedule, with flexible or fixed anchor modes, date macros, and per-occurrence exceptions.
---

# Recurring tasks

A **recurring task pattern** is a template that generates issues on a schedule. Instead of
remembering to create the same issue every week or month, you define the pattern once and Specivo
creates each instance for you automatically.

Recurring tasks live at **Projects → (your project) → Recurring tasks** in the left sidebar.

<!-- screenshot: recurring pattern list page -->

## What a pattern is

A pattern is not an issue itself. It holds two things:

1. **A schedule** — when and how often to fire (daily, weekly, monthly, yearly, with all the
   refinements you need).
2. **An issue template** — the fields every generated issue is born with: subject, tracker, status,
   priority, assignee, description, and metadata.

Each time the schedule fires, Specivo creates a real issue in the project using the template. The
issue is fully ordinary — you can comment on it, move it through statuses, log time, and link it to
other issues — just like one you created by hand.

## Creating a pattern

Go to the project's **Recurring tasks** area and click **New pattern**.

<!-- screenshot: recurring pattern form -->

### Name and enabled toggle

Give the pattern a clear name you'll recognize in the list (for example, "Weekly status report" or
"Monthly database backup check"). The **Enabled** toggle controls whether the pattern actively
generates issues. You can disable a pattern temporarily without deleting it.

### Schedule

The schedule section is where you define the recurrence rule.

| Field | What it controls |
|---|---|
| **Frequency** | How often: **daily**, **weekly**, **monthly**, or **yearly** |
| **Repeat every** | The interval — `2` with frequency Weekly means every two weeks |
| **On weekdays** | Which days of the week (for weekly rules, or combined with set position for monthly) |
| **On days of month** | Specific day numbers (`1`, `15`, `-1` for the last day) — monthly only |
| **Set position** | The nth occurrence within the period (`1` = first, `2` = second, `-1` = last) — combine with a weekday to express "the second Tuesday" |
| **Start** | The date and time the series is anchored to (the first possible occurrence) |
| **Timezone** | The IANA timezone for occurrence computation, e.g. `Europe/London`. Occurrences fire at the same wall-clock time year-round, adjusting for daylight saving. |

!!! tip "Live preview"
    The form shows a **Next occurrences** preview as you build the rule, so you can verify the
    schedule looks right before saving.

#### Examples

- **Every Monday**: frequency Weekly, no weekday selected (anchors to the start date's weekday — make the start date a Monday), or select MO.
- **Every two weeks on Tuesday and Thursday**: frequency Weekly, interval 2, weekdays TU and TH.
- **The last day of the month**: frequency Monthly, on days of month `-1`.
- **The second Tuesday of every month**: frequency Monthly, weekday TU, set position `2`.

### Start date and timezone

The **Start** field is the series anchor: it sets both the time of day and the earliest possible
occurrence. Set the **Timezone** to the IANA zone that makes sense for the people doing the work.
Specivo keeps the wall-clock time constant across DST transitions — a 09:00 Monday pattern stays
at 09:00 local time in winter and summer.

### Anchor mode

**Anchor mode** is the most important behavioural choice:

**Fixed** (default)
: Every occurrence fires on its scheduled calendar date regardless of whether the previous instance
is closed. If the generator missed a run (downtime, maintenance), any overdue occurrences are created
the next time it runs and they stack up. Use fixed for calendar-driven events that should happen on
a specific date no matter what — standups, weekly reports, sprint ceremonies.

**Flexible**
: The next occurrence is only created once the previous instance is closed (status in the done or
closed category). There is at most one open instance at a time. Use flexible for chores where "do
it again" only makes sense after "you finished the last one" — database maintenance, security
audits, one-at-a-time review cycles.

When anchor mode is **Flexible**, an additional **Base date** setting appears and controls where
the next occurrence is measured from:

- **Scheduled date** — the next occurrence is measured from when the previous one *was supposed* to
  happen. Closing an instance late doesn't push the series forward.
- **Completion date** — the next occurrence is measured from when the previous instance actually
  closed. Useful when the gap between instances matters more than the calendar date.

### Creation lead time

**Creation lead time (days)** controls how far ahead issues are generated. The default is 30 days:
a background job runs roughly every hour and creates any issues due within the next 30 days that
haven't been generated yet. Increase this if you want issues to appear further in advance; decrease
it if you only want them to appear close to the due date.

## The issue template

The lower half of the form defines what each generated issue looks like.

| Field | What it sets |
|---|---|
| **Subject** | The issue title — supports [date macros](#date-macros) |
| **Tracker** | The issue type (Bug, Feature, Task, etc.) |
| **Status** | The starting status; leave as "Tracker default" to use the tracker's configured default |
| **Priority** | The starting priority |
| **Default assignee** | Who the issue is assigned to when created. If that person has been deactivated or has left the project since, the issue is created unassigned |
| **Description template** | The issue body — also supports date macros |

### Carry over and reset

The **Carry over & reset** section controls which template values are applied to each generated
instance:

- **Carry over description** — apply the description template to generated issues (on by default).
- **Carry over assignee** — assign generated issues to the default assignee (on by default).
- **Carry over metadata** — apply template metadata to generated issues (on by default).
- **Carry over estimated hours** — set estimated hours from the template (on by default).
- **Reset checklist** — if the template metadata includes boolean (checklist-style) fields, reset
  them to unchecked on each new instance. Useful for recurring checklists where each instance
  should start fresh.

### Assignee rotation

Instead of assigning every instance to the same person, you can **rotate** across a list of
members. Select the members to rotate through; Specivo assigns each new occurrence to the next
person in the list, cycling back to the beginning. Rotation overrides the default assignee when
both are set.

The default assignee and the people in the rotation must be active members of the project; anyone else
is refused (default assignee) or left out (rotation) when you save. If the default assignee has been
deactivated or has left the project by the time an occurrence is created, that occurrence is created
unassigned.

If the next person in the rotation can no longer be assigned when an occurrence is created (deactivated,
removed from the project, or no longer visible to the pattern's author or, for an agent's pattern, to
the person the agent works for), Specivo gives the occurrence to the next person in the list who can be.
The skipped person loses that turn: the rotation carries on from whoever got the occurrence, and the
skipped person takes their usual place again once they can be assigned. If nobody in the rotation can be
assigned, the occurrence is created unassigned. An occurrence whose assignee you changed still uses up a
rotation turn.

## Date macros

The template **Subject** and **Description** support date macros that expand to each occurrence's
local date (in the pattern's timezone). This keeps generated issues distinct — rather than ten
identical "Status report" issues, you get "Status report — 18 June 2026", "Status report — 25 June
2026", and so on.

| Macro | Expands to | Example (18 June 2026) |
|---|---|---|
| `{{year}}` | Four-digit year | `2026` |
| `{{quarter}}` | Quarter with Q prefix | `Q2` |
| `{{month}}` | Full month name | `June` |
| `{{month_num}}` | Two-digit month number | `06` |
| `{{day}}` | Two-digit day of month | `18` |
| `{{weekday}}` | Full weekday name | `Thursday` |

Month and weekday names are localized to the workspace language. If your workspace is set to French,
`{{month}}` outputs `juin`; if set to Thai, it outputs `มิถุนายน`.

!!! note "`{{quarter}}` already includes the Q"
    Write `{{quarter}} {{year}} review`, not `Q{{quarter}} {{year}} review`. The macro already
    outputs `Q2`, so the second form would produce `QQ2 2026`.

Example: a subject of `{{weekday}} standup — {{day}} {{month}} {{year}}` generates
`Thursday standup — 18 June 2026` for the occurrence on 18 June 2026.

Unknown macro names are left unchanged in the output, so a typo like `{{mnth}}` appears literally
rather than silently disappearing.

## How generation works

A background job runs roughly every hour and generates any issues that are due within the look-ahead
window and haven't been created yet. The job is:

- **Idempotent** — running it twice creates no duplicates.
- **Catch-up aware** — if a generation was missed (for example during scheduled maintenance), the
  next run creates all overdue occurrences at once (in fixed mode).
- **Fault-isolated** — a problem with one pattern never stops generation for others.

Each generated issue shows a **"Created from recurring pattern"** line in its **Activity** tab,
with a link back to the pattern. This is the provenance trail — you can always find which pattern
produced a given issue.

## Viewing a pattern

Click a pattern name from the **Recurring tasks** list to open its detail page. The detail page
shows:

- **Schedule** — the configured rule, timezone, anchor mode, and lead time.
- **Template** — the subject, carry-over settings, and rotation roster.
- **Upcoming occurrences** — the next scheduled dates within the look-ahead window. Managers can
  click **Skip** next to any upcoming occurrence to exclude it.
- **Live preview** — a refreshable view of the next occurrences the engine would generate.
- **Generated instances** — a table of every issue the pattern has produced, with its status and
  scheduled occurrence date.

<!-- screenshot: recurring pattern detail page -->

## Editing a pattern

From the detail page, click **Edit**. A notice on the form reminds you: **editing a pattern affects
future instances only**. Issues already generated keep the values they were created with; only
occurrences not yet materialized pick up the new template or schedule.

If you need the change to apply from a specific future date while preserving the history before it,
ask a project manager or use an AI agent to perform a **this-and-future split** via the API. This
terminates the old series just before the chosen occurrence and starts a fresh pattern from that
point forward.

## When the author leaves

Every issue a pattern generates is created as the pattern's **author**: the person or agent who
created it. A this-and-future split makes whoever splits the series the author of the new series
(see [Splits and edits by someone else](#splits-and-edits-by-someone-else)). Saving a pattern
needs its author to have **Add issues** in the project, and before each generation run Specivo checks that the author is still
active and still has it. For a pattern whose privacy differs from its tracker's default (read at each
run), the author also needs **Make issues private**. A Specivo administrator passes without being a
member of the project, as everywhere else; an administrator agent that works for a person counts as
one only while that person is an active administrator.

If the author was deactivated or locked, or no longer has a role with those permissions in the
project (they were removed from it, or their roles changed), no issue is created. A person removed
from a public project whose non-member role grants **Add issues** still has it. Each occurrence
whose date has passed is skipped and listed under **Skipped occurrences** with the reason "The
pattern's author is not active", "The pattern's author may not add issues" or "The pattern's author
may not make issues private" (codes `author_inactive` and `author_not_permitted`), and the
[audit log](../install/audit-log.md#recurring-patterns) records `recurring_author_refused` once per
run that skipped something. The pattern stays enabled and unchanged, so generation resumes as soon as
the author is active and has the permission again; the occurrences skipped in the meantime are not
created after the fact. This applies to people, to agents that work for a person, and to agents that
work for nobody alike.

If the workflow no longer lets the author create in the template status, the generator skips
occurrences as they become due. It checks the workflow of the person an agent author works for
as well. The reason is `template_status_not_allowed` and the audit log records whose check refused.
Restore the transition, change the template status, or have someone who can create in that status
take over the series. Skipped occurrences stay skipped when generation resumes.

If **Issue tracking** is switched off in the project's modules, nobody could see a new issue, so none
is created either: each occurrence whose date has passed is skipped with the reason "Issue tracking
is off in the project" (code `issue_tracking_off`). Nothing is written to the audit log for it, and
taking the series over does not help. Generation resumes when the module is switched on again; the
occurrences skipped in the meantime are not created after the fact.

To hand a series over, someone who has **Manage recurring tasks** and **Add issues** in the project
takes it over: they become the author, and the next due occurrence is created as them. The pattern's
detail page shows its **Author** (and, when someone else saved it last, **Last saved by**) and, for
people with **Manage recurring tasks**, a **Take over** button next to **Edit**. When **Skipped
occurrences** lists a reason a take-over clears, a notice at the top of the page says the series is
being skipped and carries the button. Confirm the dialog and the page reloads with you as the author.
Agents use the MCP tool `specivo_take_over_recurring_pattern`, and scripts the REST endpoint
`POST /api/v1/projects/{key}/recurring-patterns/{id}/take-over/` with the pattern's current
`lock_version`. The previous author gets an in-app notification ("… took over a recurring series you
authored") if they are active and can still see the pattern. A pattern whose privacy differs from its tracker's default also needs **Make issues
private**. An agent that works for a person can take a series over only if that person has the same
permissions. An agent that authors a series and has since been made to work for another person can
take its own series over to have it run for that person, and the author of a series stopped because
the agent that edited it last was moved to another person can take it over to clear that. Taking a
series over works whether or not its author is still active, so it can also hand over a series of
someone who stays; the change and the previous author are recorded in the
[audit log](../install/audit-log.md#recurring-patterns) as `recurring_pattern_taken_over`. A
take-over refused because you lack **Add issues** or **Make issues private** yourself is recorded as
`access_denied` on the pattern. The default assignee and the rotation are then judged for the new
author at every run: someone they may not assign issues to is left out.

Generation's bookkeeping (when a run last happened, the rotation's place) does not count as a change
of the pattern: a form or request that read the pattern before a generation run still saves. Two
people saving the same pattern at once still get "This pattern was changed by someone else" (409)
for the second save.

### Splits and edits by someone else

A **this-and-future split** makes the person or agent who splits the series the author of the new
series, so splitting needs the same **Add issues** (and, for a pattern whose privacy differs from its
tracker's default, **Make issues private**) as creating a pattern. The new series is then checked at
every run like any other: for its author, and, when an agent split it, for the person that agent
works for. The original series up to the split keeps its author and runs as before.

A plain edit keeps the author. Specivo records who saved the pattern last (`last_written_by_id` in the
REST API); overriding one occurrence counts as saving the pattern, skipping one does not. When that
is an agent and is not the author, each run also checks that the agent still works for the person it
worked for when it saved the pattern (else the due occurrences are skipped with the reason
`on_behalf_of_reassigned`), and, if that is a person, checks them as for an agent's own pattern (see
[Through an AI agent](#through-an-ai-agent)): they must be active, have **Add issues** in the project
and, for a pattern whose privacy differs from its tracker's default, **Make issues private**. If not, the due occurrences are skipped with the reason
`last_writer_inactive` or `last_writer_not_permitted` ("The person the agent that saved the
pattern last works for …"), or `last_writer_reassigned` when the agent now works for another
person, and the [audit log](../install/audit-log.md#what-is-recorded) records `on_behalf_of_refused`
for the agent that made the edit, naming the pattern and its author with `via` `last_writer`. The
pattern's detail page shows that agent as **Last saved by**. Only the person counts; whether that agent itself is still active does not, as
the issues are created as the author. When the author or another person saves the pattern again, or
someone takes it over, they become the last writer and this extra check no longer applies.

Only the last writer is kept on the pattern, so every update, occurrence override or skip, split
and delete by someone other than the author is also recorded in the
[audit log](../install/audit-log.md#recurring-patterns) as `recurring_pattern_written_by_other`.

## Skipping a single occurrence

From the pattern detail page, the **Upcoming occurrences** list shows each scheduled date with a
**Skip** button. Skipping removes that one date from the series — the issue is never created. If an
untouched issue was already generated for that occurrence (still in an open status with no progress
recorded), it is removed. Skipped occurrences do not count as completions in flexible mode.

The REST API can also override one occurrence's subject, description, assignee, priority, estimated
hours or metadata. Each field is checked when the override is saved, as on an issue: a blank
subject, an unknown or inactive priority, a negative estimate, metadata that breaks the project's
metadata schemas, a field sent as null (leave it out instead) or any other field is refused with 422
and nothing is saved. If the occurrence's issue was already generated, the override is applied to it
at once.

A skip or override only acts on an issue already generated for the occurrence if you can see that
issue (for an agent, the agent's own roles count, as well as its person's). If you cannot, for
example because the issue is private, the skip or override is still recorded for the series, but the
issue is left as it is and its id is not returned.

## Disabling and deleting a pattern

- **Disable** — uncheck **Enabled** and save. No new issues are generated, but existing ones
  remain and the pattern's history is preserved. Re-enable it at any time.
- **Delete** — deletes the pattern. Issues already generated survive (their link back to the pattern
  is cleared); skip and override exceptions are removed.

## Through an AI agent

Recurring patterns can also be created, updated, and inspected by a connected AI agent. See
[AI agents & MCP](../ai-agents/index.md) and the [tool catalog](../ai-agents/capabilities.md) for
the available tools.

An agent that [works for a person](../ai-agents/api-keys.md) never does more than that person could.
To create, edit, delete or split a pattern, or to skip or override one of its occurrences, the person
needs **Manage recurring tasks** in the project as well as the agent. If the occurrence already has
an issue, skipping it (which removes an untouched issue) also needs the person's **Delete issues**,
and overriding it needs the person's **Edit issues** and their workflow rules; in both cases the
person must be able to see the issue. Saving a privacy other than the tracker's default (making a
pattern private, or public on a tracker whose issues are private by default) also needs the
person's **Make issues private**. Otherwise the request is refused with 403
`on_behalf_of_not_permitted` and nothing is saved. A default assignee, a rotation or an override
may only name people the person could assign issues to.

A pattern an agent created acts, at each generation run, for the person the agent worked for when it
saved the pattern (for nobody, if it worked for nobody then). Specivo records that person with every
edit, so an agent's own later edit of the pattern records the person it works for at that time (an
override of one occurrence does not change it). If an administrator
has since made the agent work for somebody else, or for nobody, or given an agent that worked for
nobody a person, no issue is created: each occurrence whose date has passed is skipped with the reason
`on_behalf_of_reassigned`, and the [audit log](../install/audit-log.md#what-is-recorded) records
`on_behalf_of_refused` for the agent (throttled like its other rows, at most one a minute) with the
person it works for now. The issues the series would create were written for the first person, so
they are never created for the second. Deleting that person keeps the series stopped: the pattern
keeps the deleted person's id, which no agent can work for. The series resumes when the agent works for that person
again, when the agent edits the pattern again (this needs the same rights as taking it over and is
recorded as `recurring_pattern_taken_over`), or when someone takes the series over
([When the author leaves](#when-the-author-leaves)); the occurrences skipped in the meantime are not
created after the fact.

Each run also checks that the person can still add issues in the project and is still active, and, for a pattern whose privacy
differs from its tracker's default, still holds **Make issues private** there. The default is read
at each run, so changing a tracker's **Private by default** setting, or somebody else changing the
pattern's privacy, can make such a series need that permission. If not, no issue is created: each
occurrence whose date has passed is skipped (it no longer shows under **Upcoming occurrences**), and
the [audit log](../install/audit-log.md#what-is-recorded) records `on_behalf_of_refused` for the
agent. The pattern itself stays enabled and unchanged. Once the person gets access back, later
occurrences are generated again, and the occurrences skipped in the meantime are not created after
the fact. The author's own check ([When the author leaves](#when-the-author-leaves)) runs as well.
The same person check runs for a series an agent split, which it authors, and for someone else's pattern an agent
saved last (see [Splits and edits by someone else](#splits-and-edits-by-someone-else)).

The pattern page lists the latest skipped occurrences under **Skipped occurrences**, each with the
reason: skipped by a person or agent, the pattern's author is not active or lacks a permission (see
[When the author leaves](#when-the-author-leaves)), the person the agent works for is not active,
that person may not add issues or may not make issues private, or the agent now works for another
person than the one it saved the pattern for. The MCP tool
`specivo_list_recurrence_occurrences` and the `skipped` list of the REST occurrences endpoint give the
same reason as a code (`author_inactive`, `author_not_permitted` with `missing_permission` set to
`add_issues` or `set_issues_private`, `on_behalf_of_inactive`, `on_behalf_of_not_permitted` with
`missing_permission` set to `add_issues` or `set_issues_private`, `on_behalf_of_reassigned`, or `template_status_not_allowed`). Only
people and agents who may manage the project's recurring tasks see why the generator skipped an occurrence; others see that the generator skipped it (code
`generator`).
