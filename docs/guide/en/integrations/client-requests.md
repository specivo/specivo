---
description: Specivo keeps a request for what a client wrote in a chat until somebody answers, with due times, reminders and reports.
---

# Requests in chats

When a client writes in a chat, somebody should answer. Specivo keeps a **request** for what clients
wrote until staff answer, the messages are linked to an issue, or somebody says that nothing is needed.
It uses the order and the times of the messages only: no AI is needed for it. If you like, an AI can
[suggest](#suggestions-of-an-ai) what looks like a request, and a person decides.

Requests work in every chat that a [chat source](chat-sources.md) sends. You find them under
**Chats → Client requests** in the project, and on [the page of the chat](chats.md) itself. Everything
also works through the [REST API](#read-requests).

## The list of requests

![Client requests of a project](../../assets/img/client-requests.webp)

**Client requests** shows the requests of the chats you may open, the one due first at the top. The tabs:

| Tab | What is there |
|---|---|
| **Open** | Everything that waits, overdue ones too |
| **Overdue** | What has waited too long |
| **Answered without issue** | Answered, but the issue your project wants is missing. Only when [the project asks for one](#settings-of-a-project) |
| **Resolved** | Answered, linked to an issue, or in no need of a reply |

Each row shows the client, the first words, how long the request has waited in
[working hours](#working-hours), when the reply is due, and who takes care of it. The words lead to the
message in the chat. You can filter by client, assignee and chat. When somebody answers in the chat, the
row goes by itself. You do not have to load the page again.

**Assigned to me** shows the requests assigned to you in all projects. **My client requests** in the left
sidebar leads there from every page. You have that entry when you can view conversations in at least one
project that uses them.

Each row has these buttons. **Create issue** needs **Create issues**, the others need **Manage
conversations**. On the page of the chat, the same buttons stand under the first message of each request
that waits:

| Button | What it does |
|---|---|
| **Create issue** | Makes an issue from the request. The dialog shows the messages of the request, up to 50. **Copy the message into the issue** copies these and no others. It is off for a chat that only its members may open and in a public project, because more people may read the issue. Then the subject is empty too, and you write your own. The dialog says beside the box: "Everyone who can see the new issue will read the copied words." In a chat with hidden text nothing is copied |
| **Link issue** | Links the message to an issue there is already. With semantic search on, the nearest issues by meaning are listed first |
| **Assign** | Says who takes care of it. Only people who may open the chat are listed |
| **No reply needed** | Takes the request off the list. You can write a reason |
| **Reopen** | An answered request, or one that needed no reply, waits again from now on. You find these under **Resolved** |

You do not answer the client in Specivo: reply in the chat, and the request is answered.

If the client writes again or edits a message, or somebody else changes the request, while a dialog is open,
Specivo does nothing and says so. **Create issue** then shows the messages as they are now and keeps what you
typed: read them and press the button again. Close the other dialogs and open them again.

## What becomes a request

What clients write one after the other is one request. It begins with their first message, and the
time to answer counts from that one.

- Each thread of a chat has its own requests. Messages outside every thread belong together.
- Everybody who is not staff is a client: also a sender nobody mapped.
  [Who is who in a chat](chat-sources.md#who-is-who-in-a-chat) says who counts as staff.
- Mapping somebody as staff later does not close requests that are already open. Use **No reply needed**
  for those.
- Messages of bots and system messages are ignored.
- When a source sends old history (`backfill`), messages that would be overdue already open nothing.

| Status | Meaning |
|---|---|
| `open` | Waits for an answer |
| `answered` | Staff answered |
| `linked` | One of its messages is linked to an issue |
| `dismissed` | Somebody said that nothing is needed, or its messages were deleted |

### What counts as an answer

- a staff message in the same thread, sent after the client's last one;
- a staff message anywhere in the chat that replies to one of the request's messages;
- a staff reaction to one of them, if the project says so.

When the client writes again after an answer, that is a new request. An edited message or hidden text
changes no request. A deleted message leaves its request. If it was the only one, the request is
dismissed with the reason `message_removed`. A request with an issue stays `linked` until you remove the
link.

## Settings of a project

A person with **Manage project settings** finds them under **Settings → Client requests**:

![The settings for client requests](../../assets/img/client-request-settings.webp)

The same with `PATCH /api/v1/projects/ACME/`:

| Field | Meaning |
|---|---|
| `conversation_request_rule` | `every_client_message` (default), or `marked_only`: only messages somebody marks become requests |
| `request_requires_issue` | Whether an answered request still needs an issue. Default `false` |
| `requests_on_calendar` | Show client request deadlines on the [calendar](../getting-started/calendar.md), agenda and eligible feeds. Default `true` |
| `staff_reaction_answers` | Whether a staff reaction is an answer. Default `false` |
| `request_gap_hours` | Working hours until a request without an answer is overdue, from 0.25 to 240. Default 4 |
| `request_issue_gap_hours` | Working hours until an answered request without an issue is overdue, where one is needed. The same bounds. Default 24 |
| `working_hours` | When your team works, see below |
| `conversation_suggestions_auto` | Whether the project's AI provider is asked for [suggestions](#suggestions-of-an-ai) after new messages. Default `false` |
| `ai_agent_confirm` | Whether AI agents may accept and reject suggestions of others. Default `false` |

### Working hours

Only working hours count. Without any setting these are Monday to Friday, 09:00 to 18:00, in the time
zone your administrator set for the instance (**Administration → Settings**). A request from Friday at
17:00 with 4 hours to answer is due on Monday at 12:00.

```json
{"working_hours": {
  "timezone": "Asia/Bangkok",
  "weekdays": [1, 2, 3, 4, 5],
  "start": "09:00", "end": "18:00",
  "holidays": ["2026-12-10", "2026-12-31"]
}}
```

- `weekdays`: 1 is Monday, 7 is Sunday.
- `start` and `end` are the same on every working day, at least an hour apart. A shift over midnight is
  not possible; `"24:00"` is the end of the day.
- `holidays`: up to 400 days without working hours.
- `timezone`: leave it out, or send `null`, for the instance's.

The object replaces the one there was: a field you leave out goes back to its default.

When you change the hours or the working hours, the requests that wait get new due times. Those that
are overdue by the new rule are not reported at once, but after another full time to answer. If you
turn on `request_requires_issue`, nobody is told of requests answered long ago.

## Reminders

Every five minutes Specivo looks for requests that wait too long, and sends a
[notification](../notifications/index.md):

| When | Who is told |
|---|---|
| The request is overdue | The person it is assigned to. If there is none, the owners of the chat; without owners, its other members |
| It waited twice the time | Everybody with **Manage conversations** in the project who may open the chat |

- Only people who may open the chat are told, and only they see and count the notification later. An AI
  agent gets one only if the person it works for may open the chat too. An administrator without a role
  in the project is not told.
- One notification covers all overdue requests of a chat. It names the chat, never what was written.
  Click it to open the chat at the first of them.
- When somebody answers, links or dismisses a request, it leaves the notification. After the last one
  the notification is **Done**.
- After a reminder that came late, for example because the server was down, the second one comes a full
  time to answer later.
- Nobody is told while the chat is paused or archived, its source is paused, or the project is closed or
  archived.

### Who a request is assigned to

When you assign a request that waits to somebody else, they get a notification at once, also when the
first reminder has gone out already, and again when somebody reopens it. You get none when you take a
request yourself.

It is the same notification as for the reminders: one per person and chat, without what was written.
The request leaves it when it is answered, linked or dismissed, and when you assign it to another
person. An overdue reminder stays with the first person in that last case. If the project wants an issue for each answered request, it stays until there is one.

Both follow the category **Mentions and assignments** of your
[notification settings](../notifications/settings.md), also for e-mail.

## Read requests

| Call | Purpose |
|---|---|
| `GET /api/v1/projects/ACME/conversation-requests/` | The requests of the project, the one due first at the top. Filters: `status`, `overdue=true`, `client`, `assignee`, `conversation` (a chat's number) |
| `GET /api/v1/users/me/conversation-requests/` | Those assigned to you, in all projects. Filters: `status`, `overdue=true` |

You see the requests of the chats you may open, and only those are counted. The answers name the chat,
the numbers of the messages and who asked, but do not repeat what was written.

## Work with a request

| Call | Purpose |
|---|---|
| `POST /api/v1/projects/ACME/conversations/chat/7/passages/18/request/` | Mark message 18 as a request. It waits from now on. Send the `lock_version` of the message as you read it, if you like: the answer is `409` when the message was edited or hidden since |
| `PATCH /api/v1/projects/ACME/conversation-requests/{id}/` with `assignee_id` and `lock_version` | Say who takes care of it; `null` for nobody. The person must be able to open the chat, and [is notified](#who-a-request-is-assigned-to) |
| `POST …/conversation-requests/{id}/dismiss/` with `lock_version` and, if you like, a `reason` | Nothing is needed. Everybody who may open the chat can read the reason |
| `POST …/conversation-requests/{id}/reopen/` with `lock_version` | An answered or dismissed request waits again, from now on |
| `POST …/conversation-requests/{id}/link/` with `target` (`ACME-12`) and `lock_version` | Link its first message to an issue, which settles it. A dismissed request has to be reopened first |
| `POST …/conversation-requests/{id}/issue/` | Create an issue from it |

`lock_version` comes with the request. If it is not the current one, the answer is `409`: the request has
changed since you read it, for example because the client wrote again.

These need **Manage conversations**, except creating an issue: for that you need to be able to open the
chat, and **Create issues** in the project of the issue.

### Create an issue

```bash
curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversation-requests/42/issue/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" \
  -d '{"subject": "Gate does not open", "tracker_id": 1}'
```

`project_key`, `description`, `assigned_to_id`, `priority_id`, `numbers`, `versions` and `lock_version` are optional.
`numbers` lists the messages of the request the issue is made from, at most 50. The issue is linked to them.
`versions` is the `lock_version` of each of these messages, in the same order, as you read them. If one was
edited, hidden or deleted since, the answer is `409` and nothing is created. Without `versions` the messages
are copied as they read at that moment, even if you read something else.

More people can often read the issue than the chat. So `copy_quote` decides whether the client's
messages are copied into the description. Without it they are copied only from a chat that is open to
the whole project, into an issue of the same project, if that project is not public. In a chat with
hidden text nothing is copied, even with `"copy_quote": true`. When the request has several messages, words
are copied only from the ones you name in `numbers`. Without it the answer is `422`, so that you never copy a
message you have not read. The answer says in `quote_copied` what
was done. A copy stays in the issue when the message is hidden or deleted later,
and Specivo lists it: see [Issues that hold a copy](chat-sources.md#issues-that-hold-a-copy).

### Link messages to an issue

| Call | Purpose |
|---|---|
| `GET /api/v1/projects/ACME/conversations/chat/7/links/` | The issues and wiki pages the chat's messages are linked to, as far as you may see them |
| `POST …/conversations/chat/7/passages/18/links/` with `{"target": "ACME-12"}` | Link message 18. With `"last": 21` the messages from 18 to 21, by time and in the same thread, up to 50 |
| `DELETE …/conversations/chat/7/links/{id}/` | Remove a link |

This needs **Manage conversations**, and the right to edit the issue or the wiki page. A link to an
issue makes the request of these messages `linked`. When you remove the last one, the request is
`answered` if it was, otherwise `open` again.

### Which issue it may be about

`GET /api/v1/projects/ACME/conversation-requests/{id}/suggested-issues/` lists up to five issues of the
project that are nearest in meaning to the request, of those you may see. It uses the
embedding model of the semantic search; nothing is sent to an AI provider and nothing is stored.

- `available` is `false` when your instance has no embedding model.
- `indexed` is `false` while the messages are not in the semantic search yet. Ask again in a few minutes.
- `imported` is `true` when the text that was compared has words that only
  [an imported file](chat-sources.md#import-older-history) has.
- `score` is 1 for the same meaning. Link the issue yourself if it is the right one.

## Suggestions of an AI

An AI can point out what the rule cannot know. Nothing changes until a person accepts it:

| `kind` | It says | When you accept |
|---|---|---|
| `request` | These messages of clients, with nobody else writing in between, look like a request. The project's AI provider is asked for these with `marked_only` | They become a request, which waits from now on |
| `no_reply_needed` | This open request needs no reply, for example a "thank you". The provider is asked for these with `every_client_message` | The request is dismissed |

Suggestions come from an AI agent (over MCP or REST), or from the
[AI provider of the project](../projects/index.md#concept-extraction-ai) if it has one.

The suggestions stand above the messages on the page of the chat, with **Accept** and **Reject**.
**Suggest requests with AI** below the messages asks the project's provider. Without a provider it says how
an agent can do it instead.
An instance without any AI shows none of this.

| Call | Purpose |
|---|---|
| `GET …/conversations/chat/7/request-suggestions/` | What waits for a decision. With `status=accepted` or `status=rejected` the latest decided ones. `available` says whether the project has a provider |
| `POST …/request-suggestions/run/` | Ask the project's provider about the latest messages. The suggestions appear in the list a little later. At most once in two minutes for each chat |
| `POST …/request-suggestions/` with `items` | For agents: suggest something, see below |
| `POST …/request-suggestions/{id}/accept/` | Do what it says. `409` when the chat has changed in the meantime |
| `POST …/request-suggestions/{id}/reject/` | Leave everything as it is. The same messages are not suggested again |

Everybody who may open the chat can read the suggestions. The rest needs **Manage conversations**.

- A suggestion names the messages by number and holds none of their text. When one of
  the messages is edited, hidden or deleted, an open suggestion about it goes.
- `decided_channel` says how one was decided: `browser` by a person signed in, `api_key` by an agent,
  `login_token` by a script that uses a person's sign-in.
- An API key or a login token can accept or reject only if the project setting `ai_agent_confirm` is on, and never accepts
  what its own account suggested.

### What the AI provider gets

A run sends the numbers and the text of the latest messages, up to 100 of them and about 20,000 characters
in all, and whether a client or your staff wrote each. It does not say who wrote a message; a name inside
the text is sent as written. Of a long message only the first 1,000 characters are sent. Hidden text is sent as its placeholder, deleted messages are not sent, nor are messages that
only [an imported file](chat-sources.md#import-older-history) has: they start no run, and no suggestion, also of an
agent, is about them. Only the
provider of this project gets them. The tokens appear in the [AI usage](../projects/ai-usage.md) of the
person who asked, with the tool `specivo-conversations`.

With `"conversation_suggestions_auto": true` a run also starts by itself, about five minutes after a new
message and at most once in that time for each chat. Only a person signed in with **Manage project
settings** can switch it on, and the project needs a provider first. When nothing new is there to ask about, nothing is sent. The usage is logged in the name of this
person, and only chats this person may open and manage are sent: for a members-only chat they must be a
member. The runs stop when they lose the right to manage the project. When the provider is removed, the setting is switched off.

### Suggestions of your own agent

```json
{"items": [{"kind": "request", "passage_numbers": [18, 19], "quote": "open the gate"}]}
```

Up to 50 items a call. Each is checked by itself; the answer says for each whether it was stored
or why it was dropped (`reason`). The `quote` must be literally in one of the messages. It shows that the agent
has read them, and is not stored. For `no_reply_needed` name all messages of the request.

## Over MCP

With the `conversations` [toolset](../ai-agents/connecting.md#choose-toolsets), an AI agent
works on requests with `specivo_conversation_requests` (list, mark, link to an issue, create an issue,
assign, dismiss, reopen, and suggest, accept and reject [suggestions](#suggestions-of-an-ai)), and reads the messages with `specivo_read_conversation`. An agent
that acts for a person sees and changes only the requests that person could. Linking a range of messages
and removing a link go through REST. The reports below are
`specivo_conversation_report`.

## Reports

Two reports tell how the work with clients goes. You need **View conversations** and **View issues** in
the project. They count only chats you may open and issues and comments you may see, so your colleagues
may get other numbers.

You find them beside the list of requests: **Request report** and **Client activity**.

![The report on client requests](../../assets/img/client-request-report.webp)

| Call | Purpose |
|---|---|
| `GET /api/v1/projects/ACME/reports/conversation-requests/?from=2026-12-01&to=2026-12-31` | How requests are handled. Without dates: the last 30 days. At most 366 days |
| `GET /api/v1/projects/ACME/reports/client-activity/?days=14` | Clients whose issues change while their chats are silent. `days` is 1 to 180, 14 by default |

### How requests are handled

The report has a total, a row for each client and a row for each person requests are assigned to. The
rows with the most overdue requests come first. `null` stands for chats without a client of
this project and for requests nobody is assigned to. People you may not see are together in one row,
**Someone**.

| Field | Meaning |
|---|---|
| `open`, `overdue` | What waits now, however old. An answered request without an issue is overdue too, where the project wants one |
| `oldest_open_hours` | How long the oldest open request has waited, in [working hours](#working-hours) |
| `answered`, `linked`, `dismissed` | The status now of the requests that began in the period |
| `median_answer_hours` | The median time to the first answer for the requests that began in the period, in working hours. For a request that was reopened, the time since then |

The days of the period are in the time zone of the project's working hours.

### Clients whose chats are silent

For each client of the project that is not archived, the report counts what changed in the client's
issues (new issues, status changes and comments) and what clients and staff wrote in its chats. The
issues are those linked to its chats, or every issue of a project that works for this client alone. The
chats are those in all projects of the client. When every client is archived, or there is none, the page says
"This project has no active clients."

| Field | Meaning |
|---|---|
| `new_issues`, `status_changes`, `comments` | What changed in the client's issues |
| `client_messages`, `staff_messages` | What people wrote. Staff are the members of the project. Messages of bots and deleted messages do not count |
| `last_message_at` | The time of the latest message in the chats, a bot's too, also when it is older than `days`. Messages that only [an imported file](chat-sources.md#import-older-history) has do not count |

- `silent`: the issues changed, but nobody wrote in the chats you may open. The work went on, so perhaps
  you talked on the phone or somewhere else that Specivo does not record.
- `no_visible_chat` (**No chat you can open** on the page): the client has no chat that you may open. The
  report does not say whether it has another one: a client all of whose chats are closed to you is listed
  exactly like a client without a chat. Such a client can be `silent` too.
