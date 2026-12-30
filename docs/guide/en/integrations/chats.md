---
description: Read and search the group chats of a project in Specivo, say who wrote what, and turn a message into an issue.
---

# Chats of a project

When a [chat source](chat-sources.md) records a group chat, the chat has a page in the project. There you
read and search what was written, say who wrote it, and turn a message into an issue. Specivo only records:
you cannot send messages from it.

Open **Chats** in the project's sidebar. It is there when the **Conversations** module is on and your role
has **View conversations**. The list shows only the chats that you may open, with their client, the last
message and the number of open requests. You can filter it by title, state and client. Beside it are the
[client requests](client-requests.md#the-list-of-requests) of all chats and [two reports](client-requests.md#reports).

![The list of chats in a project](../../assets/img/chats-list.webp)

## Connect a chat

You need **Manage conversations** in the project, and an administrator has to
[set up the bot](chat-sources.md#set-up-a-source) first.

1. Add the bot to the group in the chat app.
2. In **Chats**, click **Connect a chat**.
3. Choose who may open it: its members (you, and the people you add) or everyone in the project who may see
   chats. If you like, choose the client.
4. Click **Get a code** and send the command, `/connect` and the code, in the group. The code works once and
   expires after 30 minutes.

![The dialog with the command to send in the chat](../../assets/img/chats-connect.webp)

The dialog says when the chat is connected and links to its page. The bot then posts the
[recording notice](chat-sources.md#the-recording-notice). What was written before is not recorded.

## Read a chat

The page opens at the last message. Scroll up for older ones. Messages are grouped by day and by who wrote
them.

![A chat with its messages, facts and people](../../assets/img/chat-page.webp)

| You see | It means |
|---|---|
| **In reply to** and a name | The message answers another one. Click it to go there |
| **Thread, 4 messages** | Click it to read only this thread |
| **Edited** | The message was changed in the chat app. Click it to see what it said before |
| **From an imported file** | Somebody [imported](chat-sources.md#import-older-history) the message; the chat itself has not confirmed it. The mark goes when the bot sends the message too |
| **Transcribed from speech** | The text of a voice message |
| `[deleted]` | The message was deleted, in the chat app or in Specivo |
| `[redacted]` | Somebody hid these words |
| An issue key | The message is linked to this issue |

Files are listed with their name and size. Specivo does not keep the files themselves.

**Search this chat** finds messages by their words. **Show in the chat** opens a result among the messages
around it.

Beside the messages you see the source, the client, whether the recording notice was posted, and where the
history starts. A note above the messages says when the chat is paused or archived, when the bot cannot read
every message, and when the chat app does not report deletions (Telegram does not).

## What you can do with a message

Click the three dots at a message, or move to them with <kbd>Tab</kbd> and press <kbd>Enter</kbd>. The arrow
keys move through the menu and <kbd>Esc</kbd> closes it.

![The menu of a message](../../assets/img/chat-message-menu.webp)

| Action | Who | What it does |
|---|---|---|
| **Copy link** | Every reader | Copies the address of this message. It opens only for people who may open the chat |
| **History** | Every reader | Shows what was changed in the message |
| **Link to an issue or page** | **Manage conversations** | The issue or page shows the message to those who may open the chat |
| **Create issue** | **Manage conversations** and **Create issues** | Makes an issue of the message. You choose whether its words are copied into it; the dialog says that everyone who can see the new issue will read them. Other messages of the same request are not copied |
| **Mark as a request** | **Manage conversations** | The message waits for an answer, see [Requests in chats](client-requests.md) |
| **Hide text** | **Manage conversations**, signed in | Replaces the message, or the words you select, with `[redacted]` for everyone |
| **Delete message** | **Manage conversations** | Deletes the message in Specivo for good |

Hidden text is gone from the page, the search and the history. Only administrators of the project or the
instance can still read it, in the history. If the words were copied into issues before, the page names those
issues, because hiding a message does not change them.

Neither action changes anything in the chat app.

## People

People choose their own names in a chat app. On the **People** tab you say who they are: a member of the
project, an external person, or nobody of these. Members of the project count as staff, all others as the
client's side. That decides [what is a request and what is an answer](client-requests.md#what-becomes-a-request).
Until you map somebody, they are marked **Not mapped**. The new name appears at all their messages at once.

![The People tab with one person mapped](../../assets/img/chat-people.webp)

**Not recorded** marks an account whose owner asked not to be recorded. **Known only from an imported file**
means that the bot has not sent a message of the account yet.

### Link your own chat account

You can also prove yourself which account is yours. Open your profile, and under **Linked chat accounts**
click **Link an account**. Send the command, `/link` and the code, to the bot in a private message. See
[what a link does](chat-sources.md#link-your-own-chat-account).

!!! warning
    Never send the bot a code that somebody else gave you. It would link your chat account to *their*
    Specivo user.

## Members

The **Members** tab lists who belongs to the chat. When a chat is open to its members only, nobody else can
open it, find it in the search or see that it exists, except administrators of the instance.

People with **Manage conversations** who may open the chat add and remove members. Only an owner makes
somebody an owner or changes who may open the chat. A chat always has an owner, so the last one cannot leave.

## Settings

| Setting | Meaning |
|---|---|
| **Title** | The name in Specivo. The name in the chat app stays |
| **Who may open it** | Its members, or everyone in the project who may see chats |
| **Client** | One of the project's [clients](chat-sources.md#clients) |
| **Recording** | **Paused** or **Archived**: new messages are not kept |
| **Keep messages for** | After this many days messages are deleted for good. Before you save a shorter time, the page says how many messages it deletes |

While an [import of older history](chat-sources.md#import-older-history) runs, or when the last one failed, the tab
shows how far it came and why it stopped.

**Legal hold** keeps a chat as evidence: no message expires, a message deleted in the chat app is only hidden,
and neither the chat nor the project can be deleted. People with **Manage project settings** set and lift it,
signed in.
