---
description: Specivo's default issue statuses and their categories, the typical New to Resolved flow, how status drives the board, and how admins customize transitions.
---

# Statuses & workflow

An issue's **status** says where it sits in its lifecycle. Specivo ships with a set of sensible
defaults, and each status belongs to a **category** that drives reports and groups statuses.

![The issues board](../../assets/img/issues-board.webp)

## The default statuses

| Status | Category | Meaning |
|---|---|---|
| **New** | backlog | Reported but not started |
| **In Progress** | active | Someone is actively working on it |
| **Resolved** | done | Work is finished (sets **% done** to 100) |
| **Feedback** | active | Waiting on input or review before it can move on |
| **Closed** | closed | Done and verified (sets **% done** to 100) |
| **Rejected** | closed | Won't be done — duplicate, invalid, or out of scope |

The four categories — **backlog**, **active**, **done**, and **closed** — are what reports and boards
group by, so the exact status names matter less than the category they fall into.

## The typical flow

Most issues follow a simple path:

**New → In Progress → Resolved**

You pick up a new issue and set it to **In Progress**, do the work, then set it to **Resolved**. Use
**Feedback** when an issue is parked waiting on someone, **Closed** once it's verified, and **Rejected**
when it won't be done at all.

## How status drives the board

The board has one lane for each status, so an issue moves across the board as its status changes: from
**New**, into **In Progress** when you start, and into **Resolved** or **Closed** when you finish. You can
also drag a card to another lane to change its status. See [Working with the board](board.md), and
[Sprints](../projects/sprints.md) for the sprint board.

## Customizing the workflow

!!! note "Admins control transitions"
    The statuses above are the shipped defaults. A project manager can customize the **workflow** —
    which status an issue may move *to* from each status, and which roles are allowed to make each
    transition. So in your project some moves may be restricted, or extra rules may apply, depending on
    your role.

With no transitions configured anywhere in the instance, you can change an issue's status
or tracker and pick any starting status for a new issue. Configured field rules still apply.

### Field rules

An administrator can also make an issue field **required** or **read-only** in a given status, per
tracker and role, for example "an issue moving to In Progress needs an assignee" or "the subject cannot
change once Resolved". Field rules are set through the REST API only (`/api/v1/admin/workflows/field-rules/`);
there is no screen for them yet. A rule can name `assigned_to_id`, `category_id`, `fixed_version_id`,
`sprint_id`, `priority_id`, `tracker_id`, `subject`, `description`, `start_date`, `due_date`,
`estimated_hours`, `original_estimate`, `remaining_estimate`, `done_ratio` or `parent_id`; any other name
is refused. Metadata fields are covered by
their [schema](../metadata/schemas.md) instead.

Rules apply to every save of an issue in that status, and judge what the save changes:

- **Read-only** refuses a new value for the field. Saving the form with the field unchanged is fine.
- **Required**, when the status changes, needs the field to have a value afterwards. While the issue
  stays in the status, only clearing the field is refused, so issues that lacked it before the rule
  stay editable.

A refused save answers `422` with `workflow_field_required` or `workflow_field_readonly` and the field
name. Administrators are not bound by field rules. A rule applies when every role you hold in the project
marks a field read-only, or any of them marks it required. On a public project, someone who is not a
member is judged by the **Non member** role; anyone else with no role in the project is refused
(`workflow_no_project_role`) wherever a rule exists.

### New issues

A new issue starts in its tracker's default status. Creating it in another status counts as a
transition from the default one, so your roles need that transition; otherwise the save answers `422`
with `workflow_transition_denied`. If the tracker has no default and you pick a status, one of
your roles must have a transition that starts from that status in the tracker's workflow.
The **New Issue** form starts on **-- Default --**.
The required fields of the status the issue is created in need a value. Read-only rules don't apply to
a new issue: they protect a value once the issue has one. Issues made from a meeting's action item or a
transcript passage start in the default status and need its required fields too.

A recurring pattern's template status is checked the same way when the pattern is saved, taken over, or
its status or tracker changes, and for anyone but its author who edits it or overrides an occurrence.
The generator checks the template status again for the author and, for an agent, the person it
works for. If the workflow refuses it, the generator [skips due occurrences](../projects/recurring-tasks.md#when-the-author-leaves).

### Other changes to an issue

- **Changing an issue's tracker** while keeping its status requires a transition to or from that
  status in the destination tracker for one of your roles. If you also change the status, your roles
  need the transition from the current status to the requested status in the destination tracker.
  The save names the tracker and status if the workflow refuses the change. Required fields in the
  destination and read-only fields protected by the source tracker still apply. Administrators
  bypass the workflow where they have administrative access.
- **Moving an issue** to another project clears its target version, sprint and category, and the
  assignee when they can't be assigned there. The move is judged like a save that clears those fields,
  by the rules of the issue's status where it is now: a field it clears that is read-only, or required,
  stops the move. In the target project the issue keeps its status, so your roles there must allow
  creating an issue in that status, with its required fields.
- **Completing a sprint** moves its unfinished issues to another sprint or the backlog without checking
  field rules, since an issue kept in a completed sprint couldn't be moved out by anyone.
- **A parent's** start date, due date and **% done** come from its children and are not judged by field
  rules.

An AI agent working for a person meets that person's workflow too: a status, a new issue or a move the
person's roles don't allow is refused with `403` `on_behalf_of_not_permitted`.

Status changes made from a repository follow the same rules: `Fixes ACME-12` in a commit moves the
issue only if its author's roles allow the transition, and merge automation only if the
**Automation** role (or the role chosen for it) does. On an instance with workflow rules, the
Automation role has no transitions until they are granted. See [Repository integrations](../integrations/repositories.md#the-automation-role).
