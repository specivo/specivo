---
description: The calendar in Specivo — My calendar and each project's calendar show due dates, start dates, versions, sprints and recurring tasks as an agenda, a month grid or a week, with overdue issues first and markers for work at risk.
---

# Calendar

The calendar shows dated work: issue due dates and start dates, version dates, sprints, the next
dates of recurring tasks, [meetings](../projects/meetings.md) and client request deadlines, as an agenda, a month or a week. There are two calendars:

- **My calendar** (**Calendar** in the sidebar, or `/calendar/`): the issues assigned to you, with
  the versions and sprints of the projects those issues are in, the recurring tasks assigned to
  you, the meetings you take part in and chat requests you are responsible for.
- **A project's calendar** (**Calendar** in the project's sidebar): everything dated in that project
  that you can see.

Both show only what you may see. A private issue appears only if you can read it, and a meeting
only if you may open it.

Meetings show at their start and end time in your time zone,
with their own colour and icon. A [meeting series](../projects/meeting-series.md) shows each of its
next meetings; cancelled ones disappear, and a moved or renamed one shows its own time and title.

Client requests appear at their due time as **Reply due**, with the client name when available. Select one to
open the [chat](../integrations/chats.md) at the first message of the request.
You must be able to open the chat and be the assignee or someone who would receive the first
reminder. This usually means the chat owners when the request has no eligible assignee.
An answered request appears as **Issue due** while the project requires an issue and the request
still counts for reminders. Linking or dismissing it removes its deadline. Projects can turn off
these deadlines through the `requests_on_calendar` project setting.

<!-- screenshot: My calendar, agenda with an Overdue group and an at-risk marker (ACME data) -->

## The agenda

The calendar opens on today and shows two weeks. Each day that has something scheduled gets a
heading with its date, and today is marked **Today**. Within a day, items with a time come first,
then the all-day ones. Days follow the time zone in your profile, so "today" is your today, and
dates are written in your language.

Each item shows:

- what it is: **Due**, **Starts**, **Version**, **Sprint** or **Recurring**;
- the issue key and title, as a link that opens it;
- the status, and on My calendar the project key;
- markers for issues at risk (see below).

**Overdue** sits above the days: the open issues that were due before today, oldest first, each
with its due date.

### Moving through time

- **Previous** and **Next** move by the period shown; **Today** goes back to the current two weeks.
- **Show two more weeks**, under the list, adds two more weeks to the same page, up to twelve weeks.

The address in the browser changes with every step, so you can bookmark a period, share it, reload
it or come back to it with the browser's Back button. The calendar works without JavaScript too.

### Filters

- **Show** picks the kinds of items: **Due dates**, **Start dates**, **Versions**, **Sprints**,
  **Recurring tasks**, **Meetings** and **Requests**. Tick the ones you want and select **Apply**. With every kind
  unticked the calendar shows nothing and asks you to tick at least one.
- **Assignee** (project calendar only) narrows the issues and recurring tasks to one person. Start
  typing a name and pick it, or pick **Me**. Versions and sprints stay: they are the project's dates.
  A deactivated person's address still works while they are the assignee of issues you can see in
  the project; otherwise the calendar says it found no one by that name and shows everyone.

**Clear filters** shows everything again. The filters are part of the address, like the period.

## Month

**Month** in the view switch shows the month as a grid: one row per week, one column per weekday.
Days of the months before and after are greyed, and today has a gold edge.

- An item that covers several days is drawn as one bar across them: a sprint, and an issue with a
  start date and a due date on different days (in the month and week, such an issue is one bar from
  start to due instead of a **Starts** and a **Due** item). A bar that runs into the next week
  continues in the next row.
- A day shows up to three items, then **+2 more** (or however many there are). Select it to see the
  whole day in a small window; **Escape** or the close button closes it.
- Select a day's number to pick that day: its items are listed in full under the grid, with their
  status and markers.
- **Previous** and **Next** move by a month; **Today** comes back to the current month.

On a phone or a tablet the grid shows each day's number and a dot with the number of items. Tap a
day to list its items under the grid.

**Keyboard:** the grid is one stop when you press Tab. The arrow keys move a day or a week, **Home**
and **End** go to the start and end of the week, **Page Up** and **Page Down** move four weeks.
**Enter** lists the day's items. A screen reader hears each day's date and how many items it has.

<!-- screenshot: project calendar, Month view with a sprint bar, an issue span and "+N more" (ACME data) -->

## Week

**Week** shows the seven days of a week side by side; sprints and issue spans run across the days as
bars. A day shows up to twelve items, then **+N more**, which opens the whole day in a small window,
as in the month. **Previous** and **Next** move by a week.

When the week has meetings, an hour grid under the days shows them as blocks from their start to
their end, labelled with the hours in your language's clock (**9 AM** in English, **09** in Thai or
French). A block shows its start and end time where it is wide enough, and a 30-minute meeting keeps
its time and title on one line. Meetings that overlap share the day's width; when more than three
overlap, three are shown and **+N** next to them opens the whole day. A day's heading also opens the
day's list when it has items.

On a phone or a tablet the week shows one day at a time: **Previous day** and **Next day** move
through it.

<!-- screenshot: project calendar, Week view (ACME data) -->

## Views, the first day of the week, and the address

Switching between **Agenda**, **Month** and **Week** keeps the date you are on and your filters. The
calendar opens in **Agenda**; the view you pick is part of the address, so a bookmark or a shared
link opens the same view.

Weeks start on the day your language uses (Sunday in English, Monday in French, for example). To
choose another, open **Preferences** and set **Week starts on** to **Monday**, **Sunday** or
**Saturday**; **As in my language** goes back to the default.

Above the month and the week, **Overdue** is folded into one line with the number of open issues
that were due before today; open it to see them.

The month and the week show up to 500 items. A period with more says that not every item is shown:
untick some kinds or pick a shorter period. The agenda lists up to 2,000.

## Markers

A marker is a badge on an item that says what is wrong and why:

| Marker | Meaning |
|---|---|
| **Overdue** | The issue is open and its due date has passed, or the request is past its due time. |
| **Due after version 1.4.0 (Dec 1)** | The issue is due after the date of the version it is planned for. |
| **Due after Sprint 12 ends (Dec 4)** | The issue is due after its sprint ends. |
| **Starts before ACME-12 is due (Dec 6)** | The issue starts before an issue that precedes it is due. Shown only when you can see that issue. |
| **Past its date with open issues** | A version whose date has passed still has open issues. |

All but **Overdue** mark the item as *at risk*: the plan and the dates disagree. Fix it by moving the
due date, the version or sprint, or the predecessor. Closed issues never carry markers.

## Subscribe from a calendar application

**Subscribe** at the top of either calendar opens [Calendar feeds](calendar-feeds.md) with the form
filled in for your items or for that project, so the same dates show up in Google Calendar, Apple
Calendar, Outlook or Thunderbird. Choose **Requests** in the feed settings to include your chat deadlines.

## When the calendar is empty

"Nothing scheduled" means no item in the period has a date in it. Issues appear once they have a
due date or a start date. Turning off issue tracking hides issue dates.

When a period holds more items than one page shows, a note says so: untick some kinds or look at a
shorter period.
