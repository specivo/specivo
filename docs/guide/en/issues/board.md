---
description: Working with the issue board and the sprint board in Specivo — lanes and paging, moving issues by drag and drop or the Move to menu, and how the board updates when others make changes.
---

# Working with the board

The **board** shows issues as cards in lanes, one lane for each status. There are two boards: the
project **board**, and the [sprint board](../projects/sprints.md#the-sprint-board) for one sprint. They
work the same way.

To open the project board, go to **Issues** in a project and switch from **List** to **Board**. It uses
the same filters as the list, so you can look at one release, one tracker or one person's work as a
board. See [Finding issues](finding.md#the-board).

![The project board](../../assets/img/issues-board.webp)

## Lanes and paging

Each lane has a header with the status name and the number of issues in it. The number is always the
true total, however many issues the project has.

A lane shows a limited number of cards. Use **Cards per column** above the board to show 10, 25 or 50.
When a lane has more cards than fit, a pager at the bottom of that lane shows where you are, for
example **21–30 of 170**, with buttons for the first, previous, next and last page.

- Paging changes **only that lane**. The rest of the board, and the address of the page, stay as they
  are. Your filters apply to every lane.
- Screen readers hear "Showing 21–30 of 170" when you page, and focus stays on the pager button.
- Without JavaScript, a pager button opens that lane as a page of its own, with a **Back to the board**
  link.

## Moving an issue to another status

If you may edit issues in the project, you can move a card to another lane. The move changes the
issue's status, exactly as if you had set it on the issue page. It is recorded in the
[history](updating.md#everything-is-recorded), and it sends notifications and
[webhooks](../integrations/webhooks.md) like any other edit.

### Drag and drop

1. Press a card and drag it. On a touch screen, **press and hold** the card for a moment first; a quick
   swipe still scrolls the board.
2. The lanes the workflow allows for this issue get an outline. The other lanes are dimmed and refuse
   the drop.
3. Drop the card on an outlined lane.

Press <kbd>Esc</kbd> to cancel a drag.

### The Move to menu

Every card you can move has a button with a four-way arrow at its top right. It opens a
menu headed **Move ACME-12 to** (with the card's own key) that lists the statuses this issue may move to. Choose one with the mouse, or use the arrow
keys, <kbd>Home</kbd>, <kbd>End</kbd> and <kbd>Enter</kbd>. <kbd>Esc</kbd> closes the menu. Screen
readers announce the move.

![The Move to menu on a card](../../assets/img/board-move.webp)

### What the board allows

- Which lanes you can move to follows the [workflow](statuses-workflow.md): the issue's tracker, its
  current status and your roles. Administrators, and projects without workflow rules, can move a card
  to any status.
- The card moves at once. If Specivo refuses the change (the workflow does not allow it, you may not
  edit the issue, someone else changed it first, or the network failed), the card goes back and a
  message says why. When someone else changed the issue first, the board also refreshes.
- If the new status needs fields that are still empty, the edit form opens with that status already
  chosen. Fill in the fields and save to finish the move.
- The order of cards inside a lane follows the board's sort. Dragging does not change it.

## Live changes

The board updates by itself when someone else changes an issue on it, without a reload and without
disturbing you. See [Live updates](../notifications/live-updates.md) for the general rules.

![A board card with a highlight and a note who moved it](../../assets/img/board-live.webp)

- A change to the status, subject, assignee, priority, tracker, sprint, privacy or release refreshes
  the board after about half a second. Your filters, the page of each lane, the horizontal scroll and
  the keyboard focus stay as they are.
- A changed card gets a ring that fades after a few seconds (it stays still if your system asks for
  reduced motion), and a short note under the title: **Maya Chen moved this to In Progress**, **Maya
  Chen updated this**, or **Maya Chen created this** for a new issue. A service account shows as
  **(automation)**. A person you are not allowed to see is left out of the note. Your own changes show
  no note.
- **While you are using the board**, with the pointer or the focus inside it, changes wait behind a
  button: **Board updated, 3 changes. Refresh**. They apply when you click it, or after the board has
  been idle for 2 seconds. When more than 10 changes arrive at once, they always wait for your click.
- A card you can no longer see, because it was made private or your access ended, disappears on the next
  refresh.
- Screen readers hear up to three sentences such as "ACME-12 moved to In Progress by Maya Chen", then
  "and 4 more changes". You can turn this off in the
  [notification settings](../notifications/settings.md#announcements).
- When live updates are paused, the board stays as it is and shows **Live updates paused.
  Reconnecting…**. Reload to see changes.

Visitors who are not signed in, and browsers without JavaScript, get the same board without live
updates and without moving cards.

## What's next

- [Statuses & workflow](statuses-workflow.md) — which statuses exist and who may move issues between them.
- [Sprints](../projects/sprints.md) — the sprint board in context.
- [Live updates](../notifications/live-updates.md)
