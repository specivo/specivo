# Chat sources

A chat source is a bot service that sends the messages of a group chat to Specivo, where they become
a conversation of a project. Specivo does not talk to the chat platform and never holds the bot's
token there. The service does that, and sends what it receives through the REST API on this page.

## Set up a source

An administrator does this once per bot service:

1. Create a **service account** for the bot in **Administration → Users**
   (see [Use a dedicated service account](../ai-agents/api-keys.md#use-a-dedicated-service-account)).
2. Turn on the **Conversations** module in each project that takes chats, and add the account to the
   project with a role that has **Send messages to conversations** and nothing else. The bot needs no
   right to read, and with this role it can read no conversation.
3. Create an API key for the account, limited to those projects.
4. Create the source:

```bash
curl -X POST https://specivo.example.com/api/v1/conversation-sources/ \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"kind": "telegram", "name": "Team bot", "service_account_id": 12}'
```

| Field | Meaning |
|---|---|
| `kind` | `telegram`, `slack`, `whatsapp`, `teams` or `generic` |
| `name` | Up to 100 characters |
| `service_account_id` | The only account that may send for this source |
| `settings.default_access` | Who may open a chat whose connect code does not say: `members` (default) or `project` |
| `settings.require_notice` | Whether a chat has to be told that it is recorded. Default `true`. The bot is told this setting; Specivo does not check it yet |
| `settings.on_source_delete` | What happens to a message deleted in the chat: `purge` (default) or `hide`, see [Edits and deletions](#edits-and-deletions) |

`GET /api/v1/conversation-sources/` lists the sources. `PATCH /api/v1/conversation-sources/{id}/`
with the current `lock_version` changes one. `"status": "paused"` stops it: everything the bot tries
to store is answered `409 source_paused` until you set it to `active` again.

If the service account works for a person, that person needs **Send messages to conversations** in
the project too. Otherwise calls are refused with `403 on_behalf_of_not_permitted`.

## Connect a chat

A chat is connected with a code, so nobody can add the bot to a group and send its messages to your
project.

1. A person with **Manage conversations** makes a code for the project:

    ```bash
    curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversations/connect-codes/ \
      -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" -d '{"access": "members"}'
    ```

    The answer holds the `code` and `expires_at`. The code is shown once, works for one chat, and
    expires after 30 minutes. `access` may be left out: the source's default applies then.

2. The person sends the code to the bot in the chat.
3. The bot reports the chat with the code, and Specivo creates the conversation. The person who made
   the code is its author and first owner.

A code sent to the bot in a chat that is already connected is used up without connecting anything. A
code also stops working when the person who made it loses **Manage conversations** in the project or
their account is locked.

## What the bot service sends

Every call uses the API key of the source's service account. For any other account, administrators
included, the source does not exist there (404). `{chat}` is the chat's id at the platform, up to
200 characters, URL-encoded. It cannot contain a slash.

| Call | Purpose |
|---|---|
| `PUT /api/v1/conversation-sources/{id}/chats/{chat}/` | What the platform says about the chat: `title`, `type`, `can_read_all`, `member_count`, and `connect_code` the first time. 201 when this connected the chat, otherwise 200. Without a code, an unknown chat is `404 chat_not_connected` |
| `POST /api/v1/conversation-sources/{id}/chats/{chat}/events/` | A batch of events: messages and what happens to them |
| `GET /api/v1/conversation-sources/{id}/chats/{chat}/cursor/` | The bot's reading position |
| `PUT /api/v1/conversation-sources/{id}/chats/{chat}/cursor/` | Move it |
| `GET /api/v1/conversation-sources/{id}/chats/` | The connected chats |

The conversation's title follows the platform's title until somebody renames the conversation in
Specivo.

### Messages

```json
{
  "mode": "live",
  "events": [
    {
      "type": "message",
      "external_id": "1042",
      "version": 0,
      "occurred_at": "2026-12-03T10:41:00+07:00",
      "sender": {"external_user_id": "501", "display_name": "Dana Wong", "username": "dana", "is_bot": false},
      "text": "The gate opens at nine.",
      "text_origin": "typed",
      "reply_to_external_id": "1040"
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `mode` | `live` (default), or `backfill` for older history |
| `type` | `message`. The other types are [below](#other-events) |
| `external_id` | The message's id, unique in the chat. A string of up to 200 characters |
| `version` | `0` for the first form. An edit is the same event, complete, with a higher number, for example the time of the edit |
| `occurred_at` | When the message was sent, with an offset; at most ten years ago and one hour from now. The first time received stays, also after an edit |
| `sender` | Who sent it. `external_user_id` is required. Without a name, readers see "Unknown sender". Leave `sender` out only for a system message |
| `text` | Required; empty only for a message with attachments. Line breaks become spaces and invisible characters are removed. Text over 10,000 characters is cut, and the result says `truncated` |
| `text_origin` | `typed` (default), `transcription`, `caption` or `system` |
| `reply_to_external_id` | The message this one answers. It may arrive later |
| `thread` | The topic the message belongs to: `external_id`, and `title` if you know it. The latest message with a title names the thread. If your platform has no thread names and you take one from a message's text, send it only with that message: it is removed when the message is deleted, and sending it again brings it back |
| `attachments` | Up to 20 descriptions of attached files. Specivo does not take the files |

An attachment has a `kind` (`voice`, `audio`, `video`, `photo`, `document`, `sticker` or `other`)
and, all optional, `filename`, `content_type`, `size` in bytes, `duration_ms`, `external_file_id` and
`text`: what was taken from the file, such as a voice transcript. The attachments of one
message keep 30,000 characters of it together. A search in the conversation looks
at this text and the file name too. For a voice message, send the transcript as the message's `text`
with `"text_origin": "transcription"`; without a transcript, send an empty `text` and the attachment.

### Other events

```json
{"type": "delete", "external_id": "1042"}
{"type": "reaction", "external_id": "1042", "occurred_at": "2026-12-03T10:45:00+07:00",
 "sender": {"external_user_id": "502"}, "emoji": "👍", "action": "add"}
{"type": "member", "occurred_at": "2026-12-03T09:00:00+07:00",
 "sender": {"external_user_id": "502", "display_name": "Kai Moon"}, "action": "joined"}
```

| `type` | Meaning |
|---|---|
| `delete` | The message was deleted in the chat. It may come before its message, which is then not stored |
| `reaction` | Somebody added an emoji to a message (`add`) or took it back (`remove`). Of two events about one reaction the later one counts; at the same time, `remove` |
| `member` | Somebody `joined` or `left`. Kept with the person's name in the conversation; no message is added |

A reaction may come before its message in the same batch, but not in an earlier one.

### Batches and results

A batch holds up to 500 events and 1 MiB. Messages may arrive in any order; people read them in the
order they were sent.

The answer is 200 with one result per event, in the same order:

```json
{"ref": "chat:ACME/7", "results": [
  {"index": 0, "external_id": "1042", "result": "stored", "number": 18, "reason": null, "truncated": false, "errors": []}
]}
```

| `result` | Meaning |
|---|---|
| `stored` | A new message, or a deletion that came before its message |
| `updated` | A higher version replaced the message, or the deletion, reaction or member event was applied |
| `duplicate` | This is stored already. Nothing changed |
| `stale` | Something newer is stored already. Nothing changed |
| `dropped` | Not stored. `reason` is `too_old_for_retention`, `redacted` (somebody hid text in this message, so it takes no edit), `deleted`, `expired`, or `unknown_message` (a reaction to a message Specivo does not have) |
| `invalid` | The event is wrong; `errors` names the fields. The other events are stored. Unknown fields count as wrong |

**After a timeout or a 5xx answer, send the same batch again.** What was stored answers `duplicate`.

### Errors for a whole call

| Status | Code | What to do |
|---|---|---|
| 400 | `invalid_json`, `invalid_batch` | The body is not a batch. Do not repeat it |
| 403 | `permission_denied`, `on_behalf_of_not_permitted` | The account, or the person it works for, lacks the permission |
| 404 | `chat_not_connected` | Ask for a connect code |
| 404 | `not_found` | Wrong source or account, or the module is off |
| 408 | `request_timeout` | The body took over a minute to arrive. Send it again |
| 409 | `conversation_paused`, `source_paused` | Keep the messages and try again later |
| 413 | `batch_too_large` | Send smaller batches |
| 422 | `too_many_events`, `connect_code_invalid` | Split the batch; ask for a new code |
| 429 | `rate_limit_exceeded`, `conversation_busy` | Wait for the seconds in `Retry-After`. `conversation_busy`: another call for the same chat is still running, so send one batch per chat at a time |

The limit is 600 calls a minute for each source, see `CONVERSATION_INGEST_RATE_LIMIT_PER_MINUTE` in
[Configuration](../install/configuration.md#repository-integrations-and-webhooks).

### Cursor

The bot can keep its reading position in Specivo. A cursor has two optional strings, `stream` and
`backfill`, of up to 500 characters each. To move it, send the one you last read as `expected`:

```json
{"expected": {"stream": "1041"}, "cursor": {"stream": "1042"}}
```

If the cursor is not `expected` any more, the answer is `409 cursor_conflict` and nothing changes, so
two copies of a bot cannot overwrite each other's position. Move the cursor after the batch is stored.

## Edits and deletions

**An edited message** shows its new text. The history of the conversation keeps the old one, with the
source's version. If somebody hid text in the message, also only a part of it, edits are not applied
any more, because they could bring the hidden words back.

**A message deleted in the chat** follows the source's setting `on_source_delete`:

- `purge`: the text is deleted for good and the message reads `[deleted]`. Its earlier texts in the
  history, its attachments and its reactions go too, and so does text that was hidden in it. The
  message keeps its number, time and sender, and answers to it stay. A thread title that came with
  it is removed; the next message with a title names the thread again.
- `hide`: the message reads `[redacted]`. A signed-in administrator of the project or of Specivo can
  still read the text in the history of what was hidden.

**A person with Manage conversations** can delete a message in Specivo, always for good, whatever the
source's setting. If somebody hid text in the message, only an administrator of the project or of
Specivo can, signed in in a browser, because the hidden text goes too:

```bash
curl -X DELETE https://specivo.example.com/api/v1/projects/ACME/conversations/chat/7/passages/18/ \
  -H "Authorization: Bearer $MY_KEY"
```

A deleted message does not come back, whatever the source sends later. Backups made before the
deletion still hold the text until they expire.

Hiding text in a message, a part of it or all of it, also hides the names and texts of all its
attachments and removes a thread title that came with it.

## What is recorded

Each batch keeps the API key, the agent session and the person the account works for, or that it
works for nobody. Setting up a source, connecting a chat, sending messages, deletions, edits that were not applied and refused calls are in
the [security audit log](../install/audit-log.md#conversations), without any message text.
