---
description: The project timeline in Specivo — a Gantt chart of the project's dated issues, grouped by version, parent or assignee, with the links between issues that follow one another, version dates, sprints and a table of the same issues. Drag a bar, or use the keyboard or a short form, to reschedule an issue and the issues that follow it.
---

# Timeline

The timeline shows a project's dated issues on a time axis, as a Gantt chart: each issue is a mark
from its start date to its due date, the issues that must follow one another are joined by lines,
and the project's version dates and sprints are marked along the way. Open it with **Timeline** in
the project's sidebar, next to **Calendar** and **Roadmap**.

If you may edit the project's issues, you can also change the plan here: drag a bar to move an
issue, or one of its ends to change one date, or use **Edit dates**. Every change shows you first
which other issues would move with it (see [Rescheduling](#rescheduling)).

You see only what you may see: a private issue you cannot read is not on the chart, not in the table
and not counted, and neither is a link to it.

<!-- screenshot: Timeline of the ACME project, grouped by version, with a broken link and the table under the chart (owner approves) -->

## What the chart shows

Each issue with a date gets one mark on its row:

| Mark | When |
|---|---|
| A bar, from the start date to the end of the due day | the issue has a start date and a due date; the darker part of the bar is its **% done** |
| A diamond on the due date | the issue has a due date only (a milestone) |
| A bar with a dashed outline that ends in an arrow at today | the issue has a start date only: it runs until today |
| A thin bar with a hook at each end | a parent issue: its dates come from its sub-issues |

The colour of a mark, and a small shape just after it, tell you how the issue stands:

- **Overdue**: red, with a filled triangle.
- **At risk** (for example due after its version's date, or starting before an issue it follows is
  done): amber, with a hollow triangle.
- **Closed**: grey, with a check mark.

The legend under the chart explains every mark and shape. The same facts are written out in the
table under the chart, so you never need the colours to read them.

- **Links between issues.** When one issue **precedes** another (see [Relations](../issues/relations.md)),
  a line with an arrow runs from the end of the first to the start of the second. When the second
  starts before the first ends, the line is red and **dashed**, and the table says
  "Starts before ACME-12 ends".
- **Today** is a red vertical line.
- **Version dates** are dashed vertical lines with the version's name.
- **Sprints** are shaded bands with the sprint's name.

Point at a mark to see the issue's key, title, dates, status, progress and what puts it at risk;
<kbd>Esc</kbd> hides it. Click a mark to open the issue, or <kbd>Ctrl</kbd> + click
(<kbd>Cmd</kbd> + click on a Mac) to open it in a new tab.

Days follow the time zone in your profile, like the [Calendar](../getting-started/calendar.md).

## Grouping

**Group by** sorts the rows into groups, each with a heading:

- **Version** (the default): by the issue's version, versions in date order, then the issues without
  one.
- **Parent**: by parent issue, so each issue's sub-issues sit under it.
- **Assignee**: by the person the issue is assigned to, then the unassigned issues.
- **None**: one list in date order.

Whatever the grouping, a parent issue is listed right before its sub-issues, and the rows of a group
are in date order.

## Zooming and moving along the time axis

- **Days**, **Weeks** and **Months** show two weeks, about three months or a year at a time, starting
  a little before today. Changing the grouping or the filters keeps the zoom.
- **Earlier** and **Later**, next to the zoom, move the window back or on by its own width: with
  **Weeks**, by about three months. **Today** centres the window on today. They work from the
  keyboard like any button, and a screen reader reads out the days shown after each move. At the
  first or last day of the chart, the button that would go further stays where it is and says so. Where you moved to is not part of the address: reloading the page, or changing the
  zoom, the grouping or the filters, starts again a little before today.
- The slider under the chart moves and stretches the window: drag it, or drag one of its ends.
- Over the chart, <kbd>Ctrl</kbd> + mouse wheel zooms, <kbd>Shift</kbd> + mouse wheel moves sideways,
  and dragging the empty part of the chart moves it too. The plain mouse wheel scrolls the page.

## Filters

Under the toolbar you can narrow the issues on the timeline:

- **Version**: one version, or **No version**.
- **Sprint**: one sprint, or **No sprint**.
- **Assignee**: one person, **Me**, or **Unassigned**.
- **Status**: **Open**, **Closed** or **Any status**.

Select **Apply**; **Clear filters** shows every issue again. The grouping, the zoom and the filters
are part of the address in the browser, so you can bookmark or share a view, and the browser's Back
button brings the previous one back.

The timeline shows up to 500 issues. When more match, a notice says so and the chart keeps the
500 nearest today; narrow the filters to see the others.

## The table under the chart

Under the chart, a table lists the same issues in the same groups and order: key, title, start date,
due date, status, % done, and the markers that say what puts an issue at risk. It also names the
links: "Follows ACME-12" for an issue that follows another as planned, "Starts before ACME-12 ends"
when the link is broken. Under the table, **Versions and sprints on the chart** lists the version
dates and sprint ranges the chart marks.

On a tablet or a phone the table comes first, and the chart, under it, scrolls sideways inside its
own box. On a phone each row of the table is a small block: the key and title, then the start and due
dates, status and % done side by side, then the markers, so you read everything without scrolling
sideways. Screen readers use the table. If you may edit issues, the table has an **Edit dates**
button on each row you can reschedule (see [Rescheduling](#rescheduling)).

## Rescheduling

You can change an issue's dates on the timeline if you may edit issues in the project. Nothing is
saved straight away: every change opens the same **Check the new dates** window as on the issue page
(see [Relations](../issues/relations.md#rescheduling-along-precedes)), which lists every issue the
change would move, with its old and new dates, before you select **Apply**.

<!-- screenshot: the Check the new dates window opened from a dragged bar on the ACME timeline (owner approves) -->

### Dragging

- **Move an issue**: drag its bar sideways. Both dates move by the same number of days.
- **Change one date**: drag the left end of a bar to change only the start date, or the right end to
  change only the due date. The start never goes past the due date.
- A **milestone** (due date only) moves its due date; a bar with a **start date only** moves its
  start date.
- While you drag, a dashed outline snaps to whole days and shows the new dates. Press
  <kbd>Esc</kbd> to stop without changing anything.
- When you let go, the **Check the new dates** window opens. **Move followers by the same amount**
  moves every issue that follows by the same number of days, earlier or later; without it, followers
  move only when they would otherwise start too early. **Apply** saves all of it; **Cancel** (or
  <kbd>Esc</kbd>) leaves every date as it was.

Some issues do not drag, and pointing at them says why:

- a **parent** issue, whose dates come from its sub-issues (change those instead);
- a **closed** issue;
- an issue you may not edit.

Dragging is available on wider screens with a mouse, trackpad or pen. On tablets and phones the chart
is for reading; use **Edit dates** in the table.

### Without dragging: the keyboard and Edit dates

- **Edit dates**: each issue you may reschedule has an **Edit dates** button in the table under the
  chart. It opens a short form with the issue's start and due dates.
- **In the table**: select a row and move between rows with the arrow keys (<kbd>Home</kbd> and
  <kbd>End</kbd> go to the first and last); <kbd>Enter</kbd> opens the date form of that row.
- **On the chart**: <kbd>Tab</kbd> reaches the bars as one stop; the arrow keys move between them
  (the chart scrolls to a bar outside the visible days) and <kbd>Enter</kbd> opens the date form.

In the form, change the start date, the due date or both, and select **Preview the change**: the
**Check the new dates** window opens as after a drag. An issue that has a date keeps one: the form
does not clear dates (do that on the issue page). After **Apply**, the chart and the table show the
new dates and the focus goes back to where you started.

### When someone else changed the issue

If the issue changed after the timeline was loaded, or while the window was open, nothing is saved.
The window closes, a notice says "ACME-12 was changed meanwhile", and the chart and the table are
read again so you can see the current dates and try again. The same happens when one of the issues
that would move changes in the meantime: the window then shows the new preview before you apply.

## Unscheduled issues

Issues without a start date or a due date cannot be placed on the axis. They are listed under
**Unscheduled**, below the table. Give one a due date, a start date or both and it appears on the
timeline. When no issue has a date yet, the page says so and links to the unscheduled list.

## Related

- [Calendar](../getting-started/calendar.md): the same dates, day by day.
- [Relations](../issues/relations.md): how an issue comes to precede another.
- [Versions & roadmap](versions.md) and [Sprints](sprints.md).
