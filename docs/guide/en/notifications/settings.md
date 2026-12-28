---
description: Choose which notifications reach your inbox and your e-mail in Specivo — the category grid, project overrides, AI and automation activity, the e-mail delay and screen reader announcements.
---

# Notification settings

The notification settings decide which events become notifications, and whether each one reaches your
inbox, your mailbox or both. They are yours alone: other people keep their own choices.

Open **Preferences** in your account menu and find the **Notifications** card, or click
**Notification settings** on the [Notifications page](index.md#the-notifications-page).

![The Notifications card on the Preferences page](../../assets/img/notification-settings.webp)

The page says that you are never notified about your own changes. That is not a setting.

## Categories and channels

The grid has one row for each category and two columns, **In-app** and **E-mail**. Tick a box to turn
that channel on for that category.

| Category | What it covers |
|---|---|
| **Mentions and assignments** | You were mentioned or assigned, replies to your comments, and [client requests](../integrations/client-requests.md#reminders) in chats that are overdue or assigned to you. **In-app** is always on and cannot be changed. |
| **Comments** | New comments on issues you follow |
| **Status and field changes** | Status changes and other field changes on issues you follow |

**Defaults:** everything is on, except e-mail for **Status and field changes**.

If you turn **In-app** off for a category but keep **E-mail** on, you still get the mail, and the
notification goes straight to **Done**.

## AI and automation activity

**AI and automation activity** controls what AI agents and automations do on issues you follow:

- **All** — treat them like people (the default).
- **Important only** — keep only their mentions, assignments and replies to you.
- **None** — no notifications about what they do.

## E-mail delay

**Delay before e-mail for comments (minutes)** is the time Specivo waits before mailing a comment or
other event, from 0 to 60. The default is 10. During the wait, more events on the same issue join the
same mail, and reading the notification in the app cancels the mail. Mentions, assignments and
client requests are always sent at once.

## Announcements

**Announce live changes to screen readers** is on by default. It makes a screen reader say that new
notifications arrived, that a board changed, or that an issue has new updates. Turn it off if the
announcements get in your way. Nothing else changes: the pages still update.

## Project overrides

Under **Project overrides** you can treat one project differently, for example to get e-mail for every
change in a project you lead, and none elsewhere.

1. Type a project's name or key in **Add project** and pick it. It appears in the list as
   **Project name (KEY)** with the same grid. All rows say **Same as above**.
2. Change the rows you want. A row you change applies only to that project. A row you leave as it is
   keeps **following your global settings**, including later changes you make to them.
3. Click **Save**.

To go back to your global settings for a project, open it and click **Remove override**, then **Save**.
A project whose rows all match your global settings is removed from the list when you save.

## Saving

Click **Save** at the bottom of the card. A message confirms **Notification settings saved.** A delay
outside 0 to 60 is refused with a message next to the field.

API clients can read and change the same settings at `/api/v1/notification-preferences/`.

## What's next

- [Notifications](index.md) — the bell, the page and the kinds.
- [Live updates](live-updates.md)
