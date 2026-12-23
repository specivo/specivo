---
description: What updates by itself in Specivo — the bell, the Notifications page, boards and the issue page — how changes are shown without disturbing you, and what the paused indicator means.
---

# Live updates

When someone changes something you are looking at, Specivo can show it without a reload. This page
lists where that happens, how the changes appear, and what to expect when live updates are not
available.

## What updates by itself

| Where | What you see |
|---|---|
| **The bell** | The unread count changes in every open tab, and the open popup refreshes |
| **The Notifications page** | A **N new notifications** button appears. See [Notifications](index.md#new-notifications-while-you-look). |
| **The project board and the sprint board** | Cards move to their new lane, with a highlight and a note who changed them. See [The board](../issues/board.md#live-changes). |
| **An issue page** | One button tells you about new comments and history entries, or that the issue was changed, and shows them. See [below](#on-an-issue-page). |

Other pages do **not** update by themselves: the issue list, the backlog, reports, the dashboard and
wiki pages. Reload them to see the latest state. This is on purpose, so that a list you are reading
or sorting never changes under you.

## How changes are shown

Live updates follow a few rules:

- A change **never moves your keyboard focus** and never scrolls the page.
- **Nothing moves under your pointer.** While you are working in an area, changes wait behind a button
  and apply when you click it, or when you stop for a moment.
- **Text you are typing is never replaced.** If a reload or refresh would lose it, Specivo asks first.
- A change says **who made it**. A change by an AI agent or an automation is labeled as such.
- **Your own changes** show nothing, in any tab.
- Motion is kept small. If your system asks for reduced motion, highlights stay still.
- Screen readers hear a short sentence for each change. You can turn this off in the
  [notification settings](settings.md#announcements); the pages still update.

## On an issue page

![An issue page that shows a new-updates pill](../../assets/img/issue-live.webp)

When someone else changes the issue you have open, one notice appears on the row of tabs. It has one
button, and what it does depends on what changed:

- **N new updates. Show**: someone commented or added a history entry, such as a file or a relation.
  Click it to open the **Activity** tab and load the new entries. The page does not scroll, and your
  comment box keeps its text and files. If you are typing a reply, or editing a comment in the
  activity, Specivo asks before it replaces it.
- **This issue was changed. Show the latest version**: someone changed a field, the title or the
  description. The button then stays in view under the header wherever you are on the page. Click it to load the whole issue again, so the title, the description, the fields and
  the activity all show the latest version. If the page holds something you typed, Specivo asks
  first. After the reload the page starts at the issue's title.

After a reconnect, for example when you come back to a tab you left in the background, the page
checks what changed while it was away. If nothing changed, nothing shows. Comments and history
entries by others show the notice with their number, and a changed field shows **This issue was
changed. Show the latest version**. If the check cannot be made, the notice reads **There may be new
updates. Show**: it loads the activity and checks again.

If the issue is deleted or moved, or you lose access to it, the page says **This issue is no longer
available here.** with a **Go to the project** button. When the issue moved to another project, a
**Reload** button follows the issue to its new address.

Private notes do not show a pill to readers who may not read private notes.

## The "paused" indicator

Live updates use a connection that Specivo keeps open while a page is shown. On a page that has live
content (a board, an issue or the Notifications page), the line **Live updates paused. Reconnecting…** shows when that
connection is down. It goes away when the connection is back.

While live updates are paused:

- Boards and issue pages stay as they were. Reload to see changes by others.
- The bell checks for new notifications **every minute**, so it keeps working.
- **Nothing is lost.** Notifications are stored on the server whether or not your browser was
  connected, and you see them when you reconnect or reload. Changes made in the meantime are also
  in the issue's history.

The indicator does not mean that your own changes failed. Saving works as usual.

If live updates stay paused, ask your administrator to check the connection. Operators can find the
steps, including the reverse proxy settings, in
[Live updates (WebSockets)](../install/configuration.md#live-updates-websockets). Some older browsers
use the one-minute check instead.

An administrator can also switch live updates off for the whole instance. Pages then use the
one-minute check, without the message.

## What's next

- [Notifications](index.md)
- [Working with the board](../issues/board.md)
