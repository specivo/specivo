---
description: Meeting series in Specivo — recurring meetings with a rule, standing topics and an agenda built from what is still open, prepared one meeting at a time, with speakers remembered from one meeting to the next.
---

# Meeting series

A **meeting series** is a meeting that repeats, such as a weekly planning or a monthly review. The
series holds the rule, the time, the participants and the **standing topics**. Its meetings are
created one at a time, when you **prepare** one, and each comes with an **agenda** built from the
standing topics and from what is still open from the meetings before it.

**Series**, at the top of the [meetings list](meetings.md#the-meetings-list), opens the project's
series (`/projects/ACME/meeting-series/`). Each row shows the series' rule and its next meeting, or
**Paused**. **New series** creates one.

Reading series needs *View meetings*; creating, editing, preparing and cancelling need *Create and
edit meetings*.

## Create a series

The form has:

- **Name**, for example "Weekly planning", and **Meeting title (optional)**: the title each meeting of
  the series gets (the name when it is empty).
- Under **When**: **First meeting**, **Starts**, **Length in minutes** and **Time zone**. The meetings
  repeat at this time in this zone, also across daylight saving changes, and everyone sees them in
  their own zone.
- Under **Repeats**: the rule, with the same controls as [recurring tasks](recurring-tasks.md), and
  **Active**. A paused series lists no next meetings, and none can be prepared.
- Under **Meetings**: **Location (optional)**, **Who can open it** (everyone in the project, or only
  the participants; this covers the series and all its meetings, see
  [Restricted meetings](meetings.md#restricted-meetings)), the **Participants**, and **Standing topics
  (optional)**: issues discussed at every meeting. The agenda lists those still open.

**Create series** saves it. **Edit** on the series page opens the same form; changes apply to meetings
not prepared yet, while meetings already prepared keep their own time, title and participants. When
you save, participants and standing topics you cannot see stay on the series; the form says how many
there are.

## The series page

![A meeting series with its next meetings and the agenda](../../assets/img/meeting-series.webp)

The page shows:

- **Prepared meetings off the schedule**, only when there are some: meetings prepared for a time the
  series' rule no longer has (after you changed the rule, say from Monday to Tuesday). Specivo never
  moves or cancels them; until you act, both they and the new schedule's meetings show on the
  calendar. For each: open it, **Edit** it to move it, or **Delete** it if you may delete meetings
  and it has no transcript or recording. Saving the series says how many there are.
- **Next meetings**, in your time zone, with the series' own time in brackets when its zone differs.
  For each:
    - **Prepare** creates the meeting from the series and opens it (**Open** once it exists);
    - **Cancel this one** cancels that meeting (it asks first). A meeting that was held cannot be
      cancelled;
    - **Agenda** shows the agenda for that meeting.
- **Agenda**, for the next meeting (or the one you picked).
- **Past meetings**, with their status and transcript state, and **All its meetings**, which opens the
  meetings list filtered to the series.
- On the right: the meeting title, the length, the location, the participants, the **Standing
  topics**, and the **Remembered speakers**.

A restricted series is hidden from everyone who is not a participant: it is missing from the list
and its page answers "not found".

### The agenda

The agenda of a meeting lists, with each issue's status:

- **Standing topics** that are still open;
- **Open action items** of earlier meetings of the series, each with the meeting it came from (see
  [Summary and outcomes](meeting-passages.md#summary-and-outcomes));
- **Open from the previous meeting**: the open issues attached to the latest earlier meeting of the
  series that was not cancelled;
- **Notes**: the meeting's own agenda text, once the meeting is prepared.

Closed issues, and issues you may not see, are left out. A meeting of a series shows its agenda at the
top of its page until it is held. An old agenda link opens the agenda of the next meeting, with a
notice.

### Remembered speakers

When you map a speaker label by hand on the [Speakers](meetings.md#speakers) screen of one meeting,
the series remembers it, and the next import into a meeting of the series maps that label by itself
(the speakers screen says "Remembered from the meeting series"). The list shows each label as it was
first heard; matching ignores case and spacing, so "Team Lead" and "team lead" are the same label.
**Forget** drops a remembered label: the next import asks who it is again. Agents and scripts read and
forget remembered speakers too, through the REST API (`/meeting-series/{id}/speakers/`) and the MCP
tool `specivo_series_speakers`.

## On the calendar

A series shows each of its next meetings on the [calendar](../getting-started/calendar.md), and is one
repeating event in [calendar feeds](../getting-started/calendar-feeds.md). Cancelled meetings
disappear, and a prepared meeting that was moved or renamed shows its own time and title (see
[Meetings on the calendar and in feeds](meetings.md#meetings-on-the-calendar-and-in-feeds)).

## What's next

- [Meetings](meetings.md) — the meeting page, importing transcripts and speakers.
- [Citing meeting passages](meeting-passages.md) — decisions and action items from a meeting.
