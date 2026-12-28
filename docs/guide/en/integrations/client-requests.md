# Requests in chats

When a client writes in a chat, somebody should answer. Specivo keeps a **request** for what clients
wrote until staff answer, the messages are linked to an issue, or somebody says that nothing is needed.
It uses the order and the times of the messages only: no AI reads them.

Requests work in every chat that a [chat source](chat-sources.md) sends. For now you work with them
through the REST API.

## What becomes a request

What clients write one after the other is one request. It begins with their first message, and the
time to answer counts from that one.

- Each thread of a chat has its own requests. Messages outside every thread belong together.
- Everybody who is not staff is a client: also a sender nobody mapped.
  [Who is who in a chat](chat-sources.md#who-is-who-in-a-chat) says who counts as staff.
- Messages of bots and system messages are ignored.
- When a source sends old history (`backfill`), messages older than the time to answer open nothing.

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

A person with **Manage project settings** sets them with `PATCH /api/v1/projects/ACME/`:

| Field | Meaning |
|---|---|
| `conversation_request_rule` | `every_client_message` (default), or `marked_only`: only messages somebody marks become requests |
| `request_requires_issue` | Whether an answered request still needs an issue. Default `false` |
| `staff_reaction_answers` | Whether a staff reaction is an answer. Default `false` |
| `request_gap_hours` | Hours until a request without an answer is overdue. Default 4 |
| `request_issue_gap_hours` | Hours until an answered request without an issue is overdue, where one is needed. Default 24 |

Hours are plain hours, with nights and weekends. New hours apply from the next request, answer or
reopening on.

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
| `POST /api/v1/projects/ACME/conversations/chat/7/passages/18/request/` | Mark message 18 as a request. It waits from now on |
| `PATCH /api/v1/projects/ACME/conversation-requests/{id}/` with `assignee_id` and `lock_version` | Say who takes care of it; `null` for nobody. The person must be able to open the chat |
| `POST …/conversation-requests/{id}/dismiss/` with `lock_version` and, if you like, a `reason` | Nothing is needed. Everybody who may open the chat can read the reason |
| `POST …/conversation-requests/{id}/reopen/` | An answered or dismissed request waits again, from now on |
| `POST …/conversation-requests/{id}/issue/` | Create an issue from it |

These need **Manage conversations**, except creating an issue: for that you need to be able to open the
chat, and **Create issues** in the project of the issue.

### Create an issue

```bash
curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversation-requests/42/issue/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" \
  -d '{"subject": "Gate does not open", "tracker_id": 1}'
```

`project_key`, `description`, `assigned_to_id` and `priority_id` are optional.

More people can often read the issue than the chat. So `copy_quote` decides whether the client's
messages are copied into the description. Without it they are copied only from a chat that is open to
the whole project, into an issue of the same project, if that project is not public. In a chat with
hidden text nothing is copied, even with `"copy_quote": true`. The answer says in `quote_copied` what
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
