---
description: The project timeline in Specivo — a Gantt chart of the project's dated issues, grouped by version, parent or assignee, with the links between issues that follow one another, version dates, sprints and a table of the same issues.
---

# Timeline

The timeline shows a project's dated issues on a time axis, as a Gantt chart: each issue is a mark
from its start date to its due date, the issues that must follow one another are joined by lines,
and the project's version dates and sprints are marked along the way. Open it with **Timeline** in
the project's sidebar, next to **Calendar** and **Roadmap**.

The timeline is for reading the plan. To change an issue's dates, open the issue (click its mark or
its key) and edit them there.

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
own box. Screen readers use the table.

## Unscheduled issues

Issues without a start date or a due date cannot be placed on the axis. They are listed under
**Unscheduled**, below the table. Give one a due date, a start date or both and it appears on the
timeline. When no issue has a date yet, the page says so and links to the unscheduled list.

## Related

- [Calendar](../getting-started/calendar.md): the same dates, day by day.
- [Relations](../issues/relations.md): how an issue comes to precede another.
- [Versions & roadmap](versions.md) and [Sprints](sprints.md).
