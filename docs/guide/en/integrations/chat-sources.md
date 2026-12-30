---
description: Set up a chat source, connect group chats to a project, map the people in them, and send messages, edits and older history through the REST API.
---

# Chat sources

A chat source is a bot service that sends the messages of a group chat to Specivo, where they become
a conversation of a project. Specivo does not talk to the chat platform and never holds the bot's
token there. The service does that, and sends what it receives through the REST API on this page.

For Telegram there is a ready bot: see [Connect a Telegram chat](telegram.md).

Before you connect a chat with people from outside, read
[Recording chats: notice and consent](../install/recording-chats.md). Whoever runs the instance is
responsible for recording lawfully.

An agent that sits in a chat itself can send messages over MCP instead, with
`specivo_ingest_messages` (toolset `conversations`, up to 100 events a call). The rules and results are
those of [the REST call](#what-the-bot-service-sends). Connecting the chat and the recording notice go through REST.

## Set up a source

An administrator does this once per bot service. First turn on the **Conversations** module in each project
that takes chats. Then open **Admin → Conversations → Sources** and choose **New source**.

![The list of chat sources, with the account, status and number of chats of each bot](../../assets/img/admin-chat-sources.webp)

In the form:

1. Choose the kind and a name.
2. Let Specivo create a service account for the bot, and pick the projects it sends to. The account gets the
   role **Conversation bot** there, which can send messages and read nothing, and an API key limited to
   these projects. You can also use a service account you have; it keeps its roles and keys. It cannot be an
   administrator, and the page of the source warns when it may do more than send messages.
3. Say whether chats need [the recording notice](#the-recording-notice), what happens to a message deleted in
   the chat, and who may open a new chat.
4. Copy the API key. **It is shown once.** The page of the source says what else the bot service needs: the
   address of your Specivo and the id of the source.

On the source's page you can change these settings, pause and resume the source, and create another key, for
example for another project. A new key does not end the old ones: revoke those on the service account's page
under **Admin → Users**.

### With the API

The same in single steps:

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
| `service_account_id` | The only account that may send for this source. An active service account that is not an administrator |
| `settings.default_access` | Who may open a chat whose connect code does not say: `members` (default) or `project` |
| `settings.require_notice` | Whether a chat takes messages only after its bot has posted [the recording notice](#the-recording-notice). Default `true` |
| `settings.on_source_delete` | What happens to a message deleted in the chat: `purge` (default) or `hide`, see [Edits and deletions](#edits-and-deletions) |

`GET /api/v1/conversation-sources/` lists the sources. `PATCH /api/v1/conversation-sources/{id}/`
with the current `lock_version` changes one. `"status": "paused"` stops it: everything the bot tries
to store is answered `409 source_paused` until you set it to `active` again. Only deletions still
count, see [While a chat or its source is paused](#while-a-chat-or-its-source-is-paused).

If the service account works for a person, that person needs **Send messages to conversations** in
the project too. Otherwise calls are refused with `403 on_behalf_of_not_permitted`.

## Connect a chat

A chat is connected with a code, so nobody can add the bot to a group and send its messages to your
project.

1. A person with **Manage conversations** makes a code for the project, on [the page of its
   chats](chats.md#connect-a-chat) or with:

    ```bash
    curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversations/connect-codes/ \
      -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" -d '{"access": "members"}'
    ```

    The answer holds the `code` and `expires_at`. The code is shown once, works for one chat, and
    expires after 30 minutes. `access` may be left out: the source's default applies then. With
    `client_id` the chat belongs to that [client](#clients) from the start.

2. The person sends the code to the bot in the chat.
3. The bot reports the chat with the code, and Specivo creates the conversation. The person who made
   the code is its author and first owner.

A code sent to the bot in a chat that is already connected is used up without connecting anything. A
code also stops working when the person who made it loses **Manage conversations** in the project or
their account is locked.

## The recording notice

A chat takes no messages until its bot has told the people there that it is recorded. After connecting a
chat, the bot:

1. Asks for the text: `GET /api/v1/conversation-sources/{id}/notice/?lang=th`. The answer has `language`,
   `version` and `text`. The language can differ from the one asked for, when there is no text in it.
2. Posts the text in the chat as plain text and pins the message.
3. Reports it with a `notice` event, to the same address as messages:

```json
{"type": "notice", "external_id": "1041", "occurred_at": "2026-12-03T10:40:00+07:00",
 "language": "en", "version": 2, "pinned": true}
```

`external_id` is the id of the message with the notice, `occurred_at` the time the platform
gives for that message. Do not use the bot's own clock: messages written before that time are lost. `language` and
`version` are those of the answer. If the bot could not pin it, it sends `"pinned": false`; messages are
taken then too. The first notice of a chat has to be the current version. If there is a newer one, the event is
`invalid`: get the text again, post it and report that one. When the message is pinned or unpinned later, send the event again with the new `pinned`.
If the notice was deleted in the chat, post it again and report the new message.

Before the report, a batch is answered `422 notice_required` and nothing of it is stored. If it has
`delete` events, it is treated as [during a pause](#while-a-chat-or-its-source-is-paused): the deletions
are applied and the other events are `paused` with the reason `notice_required`. The report may be in one
batch with messages, in any order.

What was written before the first notice is `dropped` with the reason `before_notice`, also in `backfill`
mode and when it comes from [an export file](#import-older-history).

`GET /api/v1/conversation-sources/{id}/chats/` shows each chat's `notice`. When its `state` is `out_of_date`,
there is a new text: get it, post and pin it, and report it. Check this from time to time. Messages are
taken meanwhile.

## Clients

A client is an organisation your projects work for. A client can have several projects, and a project
several clients. A chat belongs to one project and, if you like, to one of the project's clients.

People with **Manage clients** in a project add clients to it on the **Clients** page, which the sidebar shows
to them. There you create a client, change its name and notes, link it to projects, and archive it. A client's
page lists its projects and the chats held with it. **You see only the projects and chats you may open**, and
the number counts only those, so two people can see different lists.

![The page of a client with its notes, projects and chats](../../assets/img/client-page.webp)

With the API:

```bash
curl -X POST https://specivo.example.com/api/v1/clients/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" \
  -d '{"name": "Harbour Lines", "projects": [{"key": "ACME", "dedicated": false}]}'
```

| Call | Purpose |
|---|---|
| `GET /api/v1/clients/` | The clients of all your projects. `q` searches the names, `archived=true` includes archived clients |
| `GET /api/v1/projects/ACME/clients/` | The clients of one project |
| `PATCH /api/v1/clients/{key}/` with `lock_version` | Change `name`, `notes` or `home_project`, or archive the client with `"archived": true` |
| `PUT /api/v1/clients/{key}/projects/` with `lock_version` | Replace the client's projects. The home project has to be in the list. Projects you cannot see stay linked |
| `PATCH /api/v1/projects/ACME/conversations/chat/7/` with `client_id` and `lock_version` | Say which client a chat is held with; `null` takes the client off. This needs **Manage conversations** |
| `PATCH /api/v1/projects/ACME/external-participants/{id}/` with `client_id` | Say which client a person without an account belongs to. This needs **Create and edit meetings** |

- Set `dedicated` when the project exists for this client alone. All issues of the project then count as
  the client's. In other projects, an issue counts when a message of one of the client's chats is linked
  to it. A project can be dedicated to one client only.
- A chat or a person can only get a client of their own project. To choose one, you also need **View
  issues** there, with issue tracking on.
- The name must be free in the whole of Specivo, whatever its case. The key in the address is made from the
  first name and never changes.
- An archived client keeps its chats, but you cannot choose it any more. Clients cannot be deleted.
- When you unlink a client from a project, the project's chats no longer show it. Link it again and
  they do.

### Who sees clients

Everybody who can view a project's issues sees the names of its clients. In a public project that can be
every signed-in user. Visitors who are not signed in never see clients. The list does not tell whether
there are chats with a client.

Whoever can open a chat sees the name of its client. Only an administrator sees every project of a client.

### Who changes a client

A client is one shared record, and one of its projects is its **home project**. Only people with **Manage
clients** in the home project, and administrators, can rename or archive the client, read its notes, and
change its projects or its home. The other projects use the client: they can give it to their chats and
people, but cannot change it or end the link.

- The home is the first project you name when you add the client, or the one in `home_project`.
- To link another project, or to change `dedicated` for it, you need **Manage clients** there too. To unlink
  one, the permission in the home project is enough.
- To move the home, set `home_project` to another project of the client. You need **Manage clients** in both.
  The home project itself cannot be unlinked.
- If you cannot see the home project, its name is not shown to you: `home_project` is `null` and `has_home`
  is `true`.
- While issue tracking is off in the home project, only an administrator can change the client.
- **When the home project is deleted**, the client stays in its other projects, but only an administrator can
  change it. The **Clients** page tells administrators when there are such clients and lists them. In the API
  `has_home` is then `false`, and `GET /api/v1/clients/?without_home=true` lists them, also archived ones.
  The administrator sets a new `home_project`; if the client has no project left, they link
  one first.

## Who is who in a chat

Specivo knows a sender by the account's id at the platform (`external_user_id`). The name and login
are shown, but they never decide who somebody is: anybody can take a colleague's name. Each sender
counts as one of:

| Role | Who |
|---|---|
| `staff` | Mapped to a user who is a member of the project |
| `client` | Everybody else, also a sender nobody mapped |
| `bot` | An account the platform calls a bot |

### Link your own chat account

With a link you prove that a chat account is yours:

1. Signed in to Specivo, make a code: in your profile, under **Linked chat accounts**, click **Link an
   account**. You can also use the API. An API key cannot do this, so use a login
   token, which `POST /api/v1/auth/login/` returns, or a browser session:

    ```bash
    curl -X POST https://specivo.example.com/api/v1/users/me/chat-accounts/ \
      -H "Authorization: Bearer $LOGIN_TOKEN"
    ```

    The code is shown once, works for one account, and expires after 30 minutes. A new code replaces
    the one before.

2. Send the code to the bot from your chat account, in a private message. Others read what you write
   in a group, and the first account that sends the code gets the link. The bot may show whose code it
   is and ask you to confirm.

!!! warning
    Never send the bot a code that somebody else gave you. It would link your chat account to *their*
    Specivo user, and they could then read the chats you write in.

From then on you are named in every chat of that source, and you become a member of the chats you
write in, also of chats connected later. You are a plain member, never an owner, and you still need
**View conversations** in the project to open a chat. The first link of an account also covers what it
wrote before, except in chats where it was mapped to another person. If somebody removed you from a
chat, the link does not bring you back.

`GET /api/v1/users/me/chat-accounts/` lists your accounts, and
`DELETE /api/v1/users/me/chat-accounts/{id}/` removes a link. Removing it also removes the memberships
it gave you, but not one that a person gave you.

The messages you wrote stay under your name. Whoever writes with the account after that is a new sender
whom nobody mapped, because an account can change hands. So remove the link when you give an account
away. A later link, yours or somebody else's, counts from the next message on: it does not cover what
was written before it, also when the bot sends such a message late:
what counts is the time the message was sent, so keep the clocks of the bot and the server right.

A code takes effect at once in the projects the bot may send to at that moment, and elsewhere with your
next message.

An administrator can do the same for others, in every chat of the source. Setting a link needs a
browser session, reading and removing links also work with an API key:

| Call | Purpose |
|---|---|
| `GET /api/v1/conversation-sources/{id}/links/` | The linked accounts of a source |
| `PUT /api/v1/conversation-sources/{id}/links/{external_user_id}/` with `{"user_id": 12}` | Link an account to a user, in place of the one before |
| `DELETE /api/v1/conversation-sources/{id}/links/{external_user_id}/` | Remove the link |

### Map people by hand

A member of the chat with **Manage conversations** can say who a sender is.
`GET /api/v1/projects/ACME/conversations/chat/7/people/` lists the people of the chat with their role.
For a sender nobody mapped, it suggests people of the same name. That is a hint to check, not a proof.

```bash
curl -X PATCH https://specivo.example.com/api/v1/projects/ACME/conversations/chat/7/people/31/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" \
  -d '{"external_name": "Dana Wong"}'
```

Send one of `user_id`, `user_login`, `external_participant_id` or `external_name`. An empty body says
that the sender is nobody Specivo knows, and nothing maps them by itself until the account's link changes.

- Mapping to a user makes the sender staff, if the user is a member of the project. It lets nobody
  into the chat. What staff and clients write decides about [requests](client-requests.md). A new
  mapping counts from the next message on and changes no request there is.
- Mapping to an external participant is remembered: the same account is mapped by itself in the
  other chats of the project when it next writes there, but not in other projects. In a chat that is
  open to the whole project this needs another such chat to name the person already, so nobody known
  only from closed chats is shown to everybody.
- An external participant named only in a chat for its members is hidden from everybody who may not
  open that chat.

### People who do not want to be recorded

When somebody tells the bot not to record them, for example with `/norecord`, the bot passes it on:

```bash
curl -X POST https://specivo.example.com/api/v1/conversation-sources/3/identities/501/preferences/ \
  -H "Authorization: Bearer $BOT_KEY" -H "Content-Type: application/json" \
  -d '{"do_not_record": true}'
```

From then on nothing that account sends in any chat of the source is stored: its messages, edits and reactions are
answered `dropped` with the reason `do_not_record`. What was stored before stays, and deletions still
count. `{"do_not_record": false}` records the person again, from then on. The answer says what holds now: for somebody
who was [erased](../install/configuration.md#erasure-requests) and blocked it stays `true`, whatever the bot sends.

Send this only for the account that asked. An administrator signed in with a browser can set the same with `PUT` on the
same address, and only there can `false` also lift the block of an erased person.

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
| `GET /api/v1/conversation-sources/{id}/chats/` | The connected chats, with the state of their notice |
| `GET /api/v1/conversation-sources/{id}/notice/` | [The recording notice](#the-recording-notice) to post, in the language `lang` |
| `POST /api/v1/conversation-sources/{id}/links/` | Somebody sent a [link code](#link-your-own-chat-account): `external_user_id` and `link_code`, and if you like `display_name` and `username`. The answer has `user_display_name`, the name of the Specivo user the account belongs to now |
| `POST /api/v1/conversation-sources/{id}/links/check/` | The same body, before linking. The answer has only `user_display_name`, the name of the user whose code it is. The code is not used up |
| `POST /api/v1/conversation-sources/{id}/identities/{external_user_id}/preferences/` | Whether a person [wants to be recorded](#people-who-do-not-want-to-be-recorded) |

The bot should ask before it links. It checks the code, shows the name in the private chat where the code
was sent, and links the account only after the sender says yes. Somebody who was given another person's
code notices it that way. Ask them to confirm only if they made the code themselves. Send the name as
plain text, without the platform's formatting, and nowhere else: people choose their own display names.

Checking and linking together may be called 30 times a minute for each source, also with wrong codes.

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
| `text` | Required; empty only for a message with attachments. Line breaks are kept, several empty lines become one, and invisible characters are removed. Text over 10,000 characters is cut, and the result says `truncated` |
| `text_origin` | `typed` (default), `transcription`, `caption` or `system` |
| `reply_to_external_id` | The message this one answers. It may arrive later |
| `thread` | The topic the message belongs to: `external_id`. A `title` is ignored and not stored, because platforms often make it of a message's words, which would then stay after that message is deleted |
| `attachments` | Up to 20 descriptions of attached files. Specivo does not take the files |

An attachment has a `kind` (`voice`, `audio`, `video`, `photo`, `document`, `sticker` or `other`)
and, all optional, `filename`, `content_type`, `size` in bytes, `duration_ms`, `external_file_id` and
`text`: what was taken from the file, such as a voice transcript. The attachments of one
message keep 30,000 characters of it together. A search in the conversation looks
at this text and the file name too. For a voice message, send the transcript as the message's `text`
with `"text_origin": "transcription"`; without a transcript, send an empty `text` and the attachment.

**Do not build a name from a message's words.** A chat's title, a sender's name and an attachment's file
name stay when a message is deleted, so Specivo cannot remove the words a bot copied into them.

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
| `updated` | A higher version replaced the message, or the deletion, reaction, member or notice event was applied |
| `duplicate` | This is stored already. Nothing changed |
| `stale` | Something newer is stored already. Nothing changed |
| `dropped` | Not stored. `reason` is `too_old_for_retention` (older than the [chat is kept](../install/configuration.md#conversation-retention)), `redacted` (somebody hid text in this message, so it takes no edit), `deleted`, `expired`, `before_notice` (written before the chat was [told that it is recorded](#the-recording-notice)), `do_not_record` (the sender [does not want to be recorded](#people-who-do-not-want-to-be-recorded)), `erased_person` (the sender was [erased](../install/configuration.md#erasure-requests) and is not recorded any more), or `unknown_message` (a reaction to a message Specivo does not have) |
| `paused` | Not stored, because the chat or its source is paused, the chat is archived, or it has no recording notice yet; `reason` says which. Keep the event, do not move the cursor past it, and send it again later. For an archived chat [you need not wait](#while-a-chat-or-its-source-is-paused) |
| `invalid` | The event is wrong; `errors` names the fields. The other events are stored. Unknown fields count as wrong |

**After a timeout or a 5xx answer, send the same batch again.** What was stored answers `duplicate`.

### While a chat or its source is paused

Deletions are still applied, because they only remove text. So keep sending them:

- A batch with at least one `delete` event is answered 200. The deletions are applied, and every other
  event is `paused`. Keep those, do not move the cursor past them, and send them again when the pause
  is over.
- A batch with no `delete` event is answered `409 conversation_paused` or `409 source_paused`.

**An archived chat** works the same way, with the code `conversation_archived`: a message that is deleted on
the platform is deleted in Specivo too. But an archived chat does not open again by itself, so the bot need
not keep the other events. It can move its cursor on and send only the deletions. If somebody makes the chat
active again, the messages the bot did not keep are missing, unless it can read them from the platform again.

The account still needs its permission.

!!! warning
    A pause does not stop a stolen key: whoever has it can still delete messages. Revoke the key, or
    deactivate the service account. Locking the account is not enough: a lock stops passwords, not API keys.

### Errors for a whole call

| Status | Code | What to do |
|---|---|---|
| 400 | `invalid_json`, `invalid_batch` | The body is not a batch. Do not repeat it |
| 403 | `permission_denied`, `on_behalf_of_not_permitted` | The account, or the person it works for, lacks the permission |
| 404 | `chat_not_connected` | Ask for a connect code |
| 404 | `not_found` | Wrong source or account, or the module is off |
| 408 | `request_timeout` | The body took over a minute to arrive. Send it again |
| 409 | `notice_incomplete` | The recording notice cannot be given out until an administrator has [filled in who records](../install/recording-chats.md#fill-in-who-you-are) |
| 409 | `account_already_linked` | The account is linked to another user. They, or an administrator, remove that link first |
| 409 | `conversation_paused`, `source_paused` | The batch has no deletion. Keep the events and try again later |
| 409 | `conversation_archived` | The batch has no deletion. The chat takes [only deletions](#while-a-chat-or-its-source-is-paused) until somebody makes it active again |
| 413 | `batch_too_large` | Send smaller batches |
| 422 | `too_many_events`, `connect_code_invalid`, `link_code_invalid` | Split the batch; ask for a new code |
| 422 | `notice_required` | Post [the recording notice](#the-recording-notice) and report it, then send the batch again |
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

## Import older history

A bot sees only what is written while it is in the chat. If it was away, for example because its server was down, you can
bring in what is missing from the file that the chat app itself exports. This works for **Telegram supergroups
and channels** with a connected bot. It needs **Manage conversations**. There is no page for it yet; use the API.

What was written **before the chat's first [recording notice](#the-recording-notice) is never stored**, also not from
a file. Only a source with `require_notice` switched off takes such messages.

**1. Export the chat.** In Telegram Desktop, open the chat, then **Export chat history** in its menu. Choose the format
**Machine-readable JSON**. Media files are not needed. The file is `result.json`, and may have up to 50 MB and 500,000
messages. For a longer history, choose dates and make several exports.

A file of a **basic group** or a private chat is refused (`unsupported_chat_type`): there every member's app numbers the
messages differently, so Specivo could not tell which ones the bot has sent. Upgrade the group to a supergroup first.
What was written before the upgrade cannot be imported.

**2. Look at what would happen.** This stores nothing:

```bash
curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversations/chat/7/history/preview/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" --data-binary @result.json
```

| Field | Meaning |
|---|---|
| `ok`, `error` | Whether the file can be imported into this chat. If not, `error` has a `code`, the place in the file (`path`) and a `message` |
| `messages`, `first_at`, `last_at` | How many messages the file has, and from when to when |
| `already_stored` | Messages the chat has already, or had until somebody deleted them. The import counts them as `duplicate` or `deleted`, or as `too_old_for_retention` |
| `stored_from`, `too_early` | Messages written before this time are not stored, because of the recording notice or because [chats are kept only so long](../install/configuration.md#conversation-retention), and how many there are |
| `skipped` | Entries that are left out: `service` (somebody joined, a pinned message), `unsupported`, `no_text` (such as a poll), `rich_text` (a message laid out in blocks, such as a table; the file has no plain text of it), `no_sender`, `before_supergroup` (written before the group became a supergroup) |
| `people_count`, `people` | How many people wrote, and how much each |
| `sample` | The first 20 messages of the file, also those that would not be stored |

**3. Import it.** Send the same file to `.../chat/7/history/`. A small file is stored at once, and the answer is 200. For a
file over 1 MB or 500 messages the answer is `202`, and a worker stores it in the background. `history_import` in
`GET .../chat/7/` shows managers the `state`, and how many of the `entries` are done (`position`). `counts` says what
became of the messages:

| Count | Meaning |
|---|---|
| `stored` | New in the chat |
| `duplicate` | The chat had it already. It is not changed, also when the file has a newer text |
| `before_notice`, `too_old_for_retention` | Written too early, see above |
| `not_recorded` | The sender [does not want to be recorded](#people-who-do-not-want-to-be-recorded), or was [erased](../install/configuration.md#erasure-requests) and blocked. Of somebody who is recorded again, everything written before that stays out too |
| `deleted` | It was deleted in Specivo or in the chat, and does not come back |
| `invalid` | Its time is in the future or more than ten years ago, or its text is empty |
| `skipped` | Entries that are no messages |

Good to know:

- You can send the same file twice, or files that overlap. A message is stored once, whether the bot or a file
  brings it. A newer export does not change messages that are stored, also if they were edited since.
- Imported messages open no [requests](client-requests.md) and answer none, also not later, and nobody is notified. They
  count as soon as the bot has sent them too. If another one still needs an answer, mark it as a request by hand.
- Formatting is left out. A link keeps its words, not its address. Of files, only the name, type and size are kept.
- Senders are the same accounts as those the bot reports. A file never renames an account that Specivo knows. It does
  not say who is a bot, so messages of bots look like those of people. A file alone does not connect an account to the
  user who [linked it](#link-your-own-chat-account) either, whether they linked it before the import or after it: that
  happens when the bot reports the account in this chat. Until then the list of people has `imported` for it.
- Specivo takes the file as it is, and whoever imports it could have changed it. So each message that only a file brought
  says so: `imported` is `true` in `GET .../chat/7/passages/`, and `imported_by` is the person or agent who imported it.
  AI agents read `from a file imported by …` next to the sender. Search results, quotes on issues and wiki pages, the
  link graph and the context pack say so too, and a quote that is copied into a new issue begins with a note. The note
  is part of the issue's text and stays. The mark goes when the bot sends the message too.
- Such messages do not count in the [client activity report](client-requests.md#clients-whose-chats-are-silent), nor as somebody having written in the
  chat in the link graph, nor for the time of the chat's last message. They start no
  [AI suggestions](client-requests.md#suggestions-of-an-ai), are not sent to the AI provider for them, and no suggestion
  is about them. A request that rests only on such messages, because you marked one by hand, is on no calendar and
  in no feed; the list of requests has `imported` for it. Reminders and the request report still count a request that
  you marked by hand. The bot sending them starts no suggestions by itself either: the next new message does.
- **What the bot sends counts more** than a file. When the bot sends a message that only a file brought so far, its text
  and its sender replace those from the file, whatever the versions are. If the bot names no sender, the message has
  none. If the sender or the time differs, the message from the file is deleted (or hidden, as `on_source_delete` says)
  and the bot's is stored as a new one. The history says that a message from a file was replaced
  (`replaced_import`), but not what the file had said: nobody in the chat wrote that.
- What somebody deleted or hid in Specivo stays so when the bot sends it too, and the
  [audit log](../install/audit-log.md) notes it. This is only for the same message: if the time or the sender differs,
  the bot's message is stored, and the audit log has both numbers.
- When the bot reports that a message was deleted which only a file has, that message goes too. Hidden instead of
  deleted, it keeps its mark: the bot confirmed that there was a message, not what it said.
- A file adds nobody to the members of a chat, also not somebody who
  [linked their account](#link-your-own-chat-account). The next message they write there does.
- A [legal hold](../install/configuration.md#legal-hold) keeps what is in the chat. It does not let a file bring in messages
  that are older than chats are kept.
- One import runs in a chat at a time (`409 history_import_running`). To stop one, pause the chat: the import ends with the
  error `conversation_paused`. What it stored stays.
- An import acts for the person or key that started it. It ends when they lose the
  permission or change their password, or after 24 hours.
- A proxy of your own in front of Specivo has to accept 50 MB on this route. Switch off its request buffering there
  (nginx: `proxy_request_buffering off;`), or it writes the file to its own disk for a moment. The bundled nginx does not.

**Where the file is.** The preview, and the import of a small file, only read it in memory. A larger file is kept in the
database until its import ends, whether it is done, fails or is stopped, and is deleted then. A
[backup](../install/backup-restore.md) made meanwhile contains it. A message somebody deletes meanwhile is still in the
file until then, but is not stored again. When an administrator confirms the erasure of a person,
open imports of chats of the same source end and their files are deleted (`state` is `cancelled`). While the chat
itself is part of a running erasure, no import starts (`409 erasure_running`). Your own copy of `result.json` holds
other people's messages: delete it when you are done.

## Edits and deletions

**An edited message** shows its new text. The history of the conversation keeps the old one, with the
source's version. If somebody hid text in the message, also only a part of it, edits are not applied
any more, because they could bring the hidden words back.

**A message deleted in the chat** follows the source's setting `on_source_delete`:

- `purge`: the text is deleted for good and the message reads `[deleted]`. Its earlier texts in the
  history, its attachments and its reactions go too, and so does text that was hidden in it. The
  message keeps its number, time and sender, and answers to it stay.
- `hide`: the message reads `[redacted]`. A signed-in administrator of the project or of Specivo can
  still read the text in the history of what was hidden.

While the chat has a [legal hold](../install/configuration.md#legal-hold), the message is only hidden,
whatever the setting says.

**A person with Manage conversations** can delete a message in Specivo, always for good, whatever the
source's setting. If somebody hid text in the message, only an administrator of the project or of
Specivo can, signed in in a browser, because the hidden text goes too:

```bash
curl -X DELETE https://specivo.example.com/api/v1/projects/ACME/conversations/chat/7/passages/18/ \
  -H "Authorization: Bearer $MY_KEY"
```

**Deleting a whole chat** needs **Delete conversations**. If text in the chat is hidden and was not
purged, the same people as above can delete it, and also only signed in in a browser. In a source set
to `hide`, that is the case from the first message deleted in the chat. Deleting the
project deletes its chats without this check.

A deleted message does not come back, whatever the source sends later. Backups made before the
deletion still hold the text until they expire.

Hiding text in a message, a part of it or all of it, also hides the names and texts of all its
attachments.

### Issues that hold a copy

An issue made from [a request](client-requests.md#create-an-issue) can repeat what the client wrote.
Hiding or deleting the message does not change the issue, so Specivo says which issues to look at:

- The answer to hiding or deleting a message lists them in `quote_copies`.
- `GET /api/v1/projects/ACME/conversations/chat/7/quote-copies/` lists the issues with copies of all
  messages of the chat that are hidden or deleted by now, also of those deleted in the chat itself. It
  needs **Manage conversations**.

`issues` names the issues you may see, `hidden_count` counts the others: somebody who can open them has to
look. `quote_copy` is `copied` when the messages were copied, and `unknown` when the issue was made
without them but its title or description may repeat them. An issue stays in the list when you
change its description, because its history still shows the old one. Deleting the issue removes the words, and so does
[erasing the person](../install/configuration.md#erasure-requests) who wrote them.

## What is recorded

Each batch keeps the API key, the agent session and the person the account works for, or that it
works for nobody. Setting up a source, connecting a chat, mapping people, linking accounts, sending
messages, importing older history, deletions, edits that were not applied and refused calls are in the [security audit log](../install/audit-log.md#conversations), without any message text.
