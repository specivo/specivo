---
description: How notifications work in Specivo — the bell and its popup, the Notifications page with its filters, read and done, who is notified and why, and how e-mail relates to the inbox.
---

# Notifications

Specivo tells you when something needs you: someone assigned an issue to you, mentioned you, replied
to your comment, or changed an issue you follow. Each of these becomes a **notification** in your
inbox. You see them in the **bell** at the top right of every page and on the **Notifications**
page. If your administrator has set up e-mail, some of them also reach your mailbox.

You decide what you get in the [notification settings](settings.md). Pages that show new
notifications without a reload are described in [Live updates](live-updates.md).

## The bell

The bell sits in the header on every page. A badge shows how many notifications you have not read.
The badge is hidden when the count is 0 and shows **99+** above 99.

![The bell with its popup open](../../assets/img/notification-popup.webp)

Click the bell to open a popup with the newest notifications: up to 8, unread first, then recent
ones you have already read. In the popup you can:

- click a notification to open its issue (it is marked read as you go). <kbd>Ctrl</kbd>/<kbd>⌘</kbd>-click
  opens the issue in a new tab and still marks the notification read;
- click **Mark read** on one notification, or **Mark all read** at the top;
- click **View all notifications** at the bottom to open the full page.

The count updates by itself in every open tab. Press <kbd>Esc</kbd> to close the popup; focus goes
back to the bell. Screen readers hear the count in the bell's name, and a short announcement when new
notifications arrive. You can turn the announcements off in the
[notification settings](settings.md#announcements).

## The Notifications page

Click **View all notifications** in the bell's popup to open the **Notifications** page. It lists every notification, grouped by day (**Today**,
**Yesterday**, a weekday name, then the date), in your timezone and language.

![The Notifications page](../../assets/img/notifications-page.webp)

### Tabs, kinds and project

- The tabs **Inbox**, **Unread** (with a count) and **Done** pick which notifications you see. The
  inbox holds everything you have not marked done.
- The **Kind** chips filter by kind. Each shows how many unread notifications it holds. Click a chip
  to add or remove it; **All kinds** clears the choice.
- The **Project** field limits the list to one project. Start typing a project's name or key.

The filters are part of the page address, so you can bookmark a filtered view. Use **Load more** at
the bottom of the list to see older notifications.

### The kinds

Every notification has a kind. You can tell them apart by a label, an icon and a colored stripe at
the left edge.

| Kind | Label | When you get it |
|---|---|---|
| **Mentions** | Mention | Someone wrote `@yourname` in an issue description or a comment |
| **Assigned** | Assignment | An issue was assigned to you, or someone created one for you |
| **Comments** | Comment | A new comment on an issue you follow, or a reply to one of your comments |
| **Status** | Status change | The status of an issue you follow changed. The old and new status are shown. |
| **Changes** | Issue change | Another field of an issue you follow changed. Each change is shown as old → new. |
| **Client requests** | Conversation | [Client requests](../integrations/client-requests.md#reminders) of a chat were assigned to you, or are overdue and you are responsible for them or manage the project's conversations |

A comment shows the first two lines of its text. Under each notification a line says why you got it:
**You were mentioned**, **You are the assignee**, **Reply to your comment**, **You created it** or
**You are watching**.

Notifications caused by an AI agent or an automation carry an **AI agent** or **Automation** tag.
You can limit them in the [notification settings](settings.md#ai-and-automation-activity).

### Read and done

- **Unread** notifications are tinted, have a dot and bold text. Opening the issue marks its
  notifications read, so you rarely need to do it by hand. Use **Mark read** and **Mark unread** to
  change the state yourself.
- **Done** means you have dealt with it. **Done** removes a notification from the inbox and files it
  under the **Done** tab. **Move to inbox** brings it back.

If you watch an issue and no longer want to hear about it, click **Unwatch** on one of its
notifications.

### Several at once

Tick the box in front of notifications, or tick **Select all on this page**. A toolbar shows how many
are selected, with **Mark read**, **Done** (**Move to inbox** on the **Done** tab) and **Clear
selection**.

**Mark all read** at the top of the page marks everything that matches the current tab, kind and
project filters, not just what is on the screen.

### New notifications while you look

When new notifications arrive, the list does not move. A button **N new notifications** appears under
the header. Click it to load them at the top. A notification you mark done or that is merged in
another tab stays where it is, in grey, and says **No longer in this view**. It is gone the next time
the page loads. The page also works without JavaScript, with the same tabs, filters and **Load more**.

## Who is notified, and why

You get a notification when something happens on an issue and one of these is true:

| You are | You are told about |
|---|---|
| **Mentioned** | A comment that mentions you, or a description that newly mentions you |
| **The assignee** | Being assigned, and later comments, status changes and other changes |
| **A watcher** | Comments, status changes and other changes |
| **The author of a comment** that someone replied to | The reply |

Some rules always apply:

- You are **never** notified about your own actions.
- You are only notified about issues you can see. A private issue stays out of the inbox of anyone
  who may not open it. A private note reaches only people who may read private notes.
- If you lose access to an issue later, its old notifications show as "An item you can no longer
  access" without any details.
- Deleting or moving an issue notifies nobody.

### Watching an issue

You **watch** an issue automatically when you create it or when it is assigned to you, so you hear about its comments and changes until you click **Unwatch**. To follow any
other issue, open it and click **+ Watch** in the **Watchers** card of the sidebar. The same place
shows **Unwatch**. See [Updating & editing](../issues/updating.md).

### Grouping

While you have not read a notification, further events of the same kind on the same issue are added
to it instead of creating a new row. It then reads like **3 comments by Maya and Ivan**, or **2 status
changes by Maya**. After you read it, the next event starts a
new notification.

## How long notifications are kept

Notifications you have read or marked done are deleted 90 days after their last event, and unread ones
after twice that. This runs once a day. Your administrator can change the period, or keep everything,
with `NOTIFICATION_RETENTION_DAYS` (see [Configuration](../install/configuration.md)). When an issue
moves to another project, its notifications move with it.

## E-mail

E-mail needs [SMTP](../install/configuration.md#email-smtp) to be set up by your administrator. The
inbox always works without it.

Specivo sends e-mail from your notifications, so the two stay in step:

- **Mentions, assignments and replies** to your comments are mailed within seconds.
- **Comments** and other events wait for your **delay** (10 minutes by default). Everything that
  happened on one issue in that time arrives as **one mail**. It starts with a summary such as
  "3 comments by Maya and Ivan", then lists each event with its time, the comment text and the names of
  attached files.
- **Nothing is mailed if you already read the notification** or marked it done before the mail was
  due. Open the issue within the delay and no mail follows.
- Mail about **status and field changes** is off by default. Turn it on in the
  [settings](settings.md).

Before sending, Specivo checks again that you can still see the issue and that mail for that kind is
still switched on. Each mail has the usual subject `[KEY-123] issue subject`, so your mail program
keeps one conversation per issue.

If your administrator has turned on replies by e-mail, an issue notification ends with **Reply to
this e-mail to add a comment.** Your answer then becomes a comment on the issue. See
[Replying by e-mail](reply-by-email.md).

## Notifications for agents

An AI agent that works through the [MCP server](../ai-agents/index.md) has its own notifications and
can list them and mark them read. See [What needs my attention](../ai-agents/workflows.md#what-needs-my-attention).

## What's next

- [Notification settings](settings.md) — choose what reaches your inbox and your mailbox.
- [Live updates](live-updates.md) — what changes on screen without a reload.
- [Replying by e-mail](reply-by-email.md) — answer a notification from your mail program.
- [Comments & reactions](../issues/comments.md) — mentions and replies.
