---
description: Recording chats in Specivo — what the operator has to decide before connecting a chat, the notice a bot posts and pins, its texts per language, and why no message is stored before the notice is posted.
---

# Recording chats: notice and consent

A [chat source](../integrations/chat-sources.md) copies the messages of a group chat into a project. The
people in that chat are often not your colleagues, and they cannot see that a bot is recording them. This
page is for whoever runs the Specivo instance and decides which chats are connected.

## Who is responsible

**Whoever runs the instance is responsible for recording chats lawfully.** Nobody else can be: Specivo is
software you run on your own server. There is no hosted Specivo and no shared bot. You create the bot,
you run it, and the messages stay on your server.

Recording a chat is processing of personal data. Before you connect one, decide:

- **On what legal basis you record.** Often that is a contract or a legitimate interest. In some places
  you need each person's consent. The law of the participants' countries can apply as well as yours.
- **How the people in the chat are told**, also those who join later.
- **How long you keep the messages.** Specivo [deletes chats after 24 months](configuration.md#conversation-retention)
  unless you set another time.
- **Who answers** when somebody asks what is stored about them or wants it removed.
- **Whether anything leaves your server.** If your bot turns voice messages into text with a service, the
  audio goes to that service.

Do not connect a chat whose people have not been told.

Specivo gives you tools for this: the notice described here, deleting and hiding messages, and an audit
log. They do not make a recording lawful by themselves, and a pinned notice may not be enough where you
are. Nothing on this page is legal advice. If you are unsure, ask a lawyer.

## The notice

Your bot posts the notice in each chat, pins it if it may, and reports that to Specivo. **Until it has
reported a notice, Specivo stores no messages of that chat**, and no names of the people in it. It stores
only what the bot reports when it connects the chat: its title, its type and the number of members. This
is the source setting `require_notice`, which is on by default.

This is the English default text:

> This chat is recorded. Messages sent here are copied to the project workspace of [organisation] so that
> requests are tracked and answered. Voice messages are turned into text. The team working with you can
> read them. To have a message removed, reply to it with /forget. To stop your own messages being
> recorded, send /norecord to this bot in a private chat. Questions: [contact].

Check that it is true for you before you use it. `/forget` and `/norecord` are commands of the bot, not
of Specivo:

| Command | What the bot has to do |
|---|---|
| `/forget`, as a reply to a message | Send a [`delete` event](../integrations/chat-sources.md#other-events) for that message. It should do so only for the message's own author, or for somebody you trust with it. With `on_source_delete` set to `hide`, administrators can still read the message, so do not promise that it is removed |
| `/norecord`, in a private chat with the bot | Tell Specivo with the [preferences call](../integrations/chat-sources.md#people-who-do-not-want-to-be-recorded). It then stores nothing new from that person. What is stored already stays; to remove it too, use an [erasure request](configuration.md#erasure-requests) |

If your bot does not have these commands, or does not turn voice messages into text, publish a text of
your own that leaves them out.

### Fill in who you are

`[organisation]` and `[contact]` in a text are replaced by two settings. An administrator fills them in under
**Admin → Conversations → Recording notice**, or with the API:

```bash
curl -X PUT https://specivo.example.com/api/v1/admin/conversations/notice-settings/ \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"organisation": "Acme Harbour", "contact": "privacy@acme.example"}'
```

Do this first. While a text names a setting that is empty, the bot is refused with `409 notice_incomplete`
and cannot post it, so no new chat starts recording.

### Write your own text

On the same page, open a language, change the text and choose **Preview**: you see it as the people in a chat
will, with the organisation and the contact filled in. **Publish** makes it the current text at once. To add
a language, type its code below the list.

![The English recording notice after publishing, with its text and earlier versions](../../assets/img/admin-chat-notice.webp)

The API does the same:

```bash
curl -X POST https://specivo.example.com/api/v1/admin/conversations/notice-texts/ \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"language": "th", "text": "แชตนี้มีการบันทึกโดย [organisation] ติดต่อ [contact]"}'
```

- A text has up to 2,000 characters and is active at once. `language` is a code such as `th` or `pt-br`.
- Every language counts its own versions. Old versions are kept, so you can look up what a chat was told:
  `GET` on the same address lists them with the words as they were posted (`filled_text`), `?language=th`
  those of one language.
- Write the placeholders exactly as above. `[organization]` or `[Contact]` is refused.
- The bot asks for a language. Without a text in it, it gets the text in the instance's default language,
  and without that the English one. A default text exists for the languages Specivo has translated it to.
- Only administrators can read or change the texts and the settings.

### When you change the text

A new text, or a changed organisation or contact in a text that names it, is a new version. Every chat
that was told in that language shows its notice as `out_of_date` until the bot has posted the new one.
The page counts these chats for each language. **Recording does not stop meanwhile**: the people there know that they are recorded. If the change is one
they must know about first, such as a new purpose, [pause the source](../integrations/chat-sources.md#set-up-a-source)
before you publish it.

## What a chat shows

The API shows the notice of a chat to everybody who can open the chat, and to its bot:

| `notice.state` | Meaning |
|---|---|
| `none` | No notice was reported. With `require_notice` on, nothing is recorded |
| `posted` | The notice is in the chat but not pinned, for example because the bot may not pin. Messages are recorded. Pin it by hand or give the bot the right, so that people who join later see it |
| `pinned` | Posted and pinned |
| `out_of_date` | A newer text exists. The bot has to post it |

A chat's first notice has to be the current text. The chat keeps only its latest notice, but each new one is
in the [audit log](audit-log.md#conversations) with version and time, for as long as you keep the log (12
months by default). If you need the proof for longer, export those rows.
The log leaves out a notice that is reported only after a newer one, unless it was posted before all others.

Specivo knows only what the bot reports. If somebody unpins or deletes the notice in the chat and the bot
does not report it, the state stays as it was.

## Which messages are recorded

With `require_notice` on, what counts is when a message was *written*:

- **Written before the first notice was posted:** never recorded, also when the bot sends it later or as
  older history, and when somebody
  [imports it from a file](../integrations/chat-sources.md#import-older-history). The same goes for reactions and for who
  joined or left before it. Specivo relies on the
  times the bot reports, but refuses a notice that claims to be older than its text.
- **Written after it:** recorded, also when the bot sends it late.
- **Recorded already:** stays, for example when you turn `require_notice` on later. Edits of such a message are applied.

**Deletions always count**, with or without a notice, because they only remove text.

**A chat that was connected before Specivo had notices** keeps its messages, but takes no new ones until
its bot reports a notice. What is written in between is not recorded.

If you tell people in another way, for example in a contract, you can
[turn `require_notice` off](../integrations/chat-sources.md#set-up-a-source) for a source. All its chats are
then recorded at once, with whatever the bot sends or somebody imports, also what was written earlier.

## See also

- [Chat sources](../integrations/chat-sources.md): set up a bot service, and
  [how it reports the notice](../integrations/chat-sources.md#the-recording-notice)
- [Erasure requests](configuration.md#erasure-requests): remove what one person wrote and said
- [Security audit log](audit-log.md#conversations): who changed a text and when each chat was told
