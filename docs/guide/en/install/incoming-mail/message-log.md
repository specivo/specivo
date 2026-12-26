---
description: The incoming mail message log. Statuses, every reason a message can be refused or ignored and what to do about it, refusal notices, processing a message again, retention and purging, and the dashboard tile and alerts.
---

# Message log and troubleshooting

Every message a source delivers gets a line in the message log, whatever happens to it. Open
**Admin → Incoming mail → Messages**.

![The message log with processed, ignored, rejected and failed messages](../../../assets/img/incoming-mail-messages.webp)

The filters are **Status**, **Reason**, **Source**, and **From (UTC)** / **Until (UTC)** for the date
the message was received. The **Became** column links to the comment a reply turned into. Reply
addresses are shown as `***`: they work like passwords.

Click a message for its details: sender and recipients, the headers that matter, the authentication
verdicts, the reasons attachments were left out, and the error of a failed attempt. Two actions
are there while the raw message is still kept:

- **Download raw** saves the message as it arrived. It needs a signed-in browser session and is
  written to the [security audit log](../audit-log.md).
- **Process again**, for a message that **Failed** for good, runs it through from the start. If it
  succeeds now, it acts like new mail: a reply becomes a comment.

![The details of one message](../../../assets/img/incoming-mail-message-detail.webp)

## Statuses

| Status | Meaning |
|---|---|
| **Waiting** | Stored, about to be processed. Normally only for seconds. |
| **Processing** | A worker is on it. |
| **Processed** | Done: a reply became a comment. |
| **Rejected** | Refused on purpose; the reason says why. Final. |
| **Ignored** | Automatic mail, a repeat, or mail nothing handles. Final. |
| **Failed** | A technical problem. Specivo tries again after 1, 5, 15 and 60 minutes; after the fifth attempt the reason becomes *Gave up after retries* and it stops. |

A message that stays **Waiting** for more than a few minutes means the worker is not running or is
overloaded; the dashboard tile counts messages waiting over 15 minutes.

## Reasons

The reason column says why a message was rejected, ignored or failed. "Notice" says whether the
person whose reply address it was gets a mail about it (see [Refusal notices](#refusal-notices)).

### The reply address

| Reason | Notice | Meaning and what to do |
|---|---|---|
| **Unreadable reply address** | no | The token in the address is damaged, often by a mail program or filter that rewrote it. |
| **Invalid reply address** | no | The token does not verify: made up, revoked (see [Revoking reply addresses](security.md#revoking-reply-addresses)), from an older key generation, or for a deleted account. Many of these in a short time raise an alert: someone may be guessing. |
| **Expired reply address** | yes | Older than **Reply address lifetime**. The person can comment on the web or answer a newer notification. |

### The sender

| Reason | Notice | Meaning and what to do |
|---|---|---|
| **Sender doesn't match** | yes | The `From` address is not the person's account address. Common causes: a second mailbox, an alias, automatic forwarding. The person should reply from their account address, or update it in their profile. |
| **Sender check failed** | yes | A trusted `Authentication-Results` header showed no pass aligned with the `From` domain (a DMARC failure, for example), or **Require a passing header** is set and there was no trusted header. Open the message to see the verdicts. See [Sender checks](index.md#sender-checks). |
| **Account not active** | no | The account is deactivated, locked, or a service account. |

### The issue and the project

| Reason | Notice | Meaning and what to do |
|---|---|---|
| **Replies switched off** | yes, once per project | Replies are off for the instance or for the issue's project. |
| **Issue not available** | yes, without naming the issue | The issue was deleted, the person can no longer see it, or the project is closed or archived. |
| **No permission** | yes | The person no longer has the **Add comments** permission in the project. |
| **Too many replies** | yes, at most once an hour | More than `MAIL_IN_REPLY_USER_PER_HOUR` (30) replies by one person, or `MAIL_IN_REPLY_ISSUE_PER_HOUR` (60) on one issue, in the past hour. |

### The content

| Reason | Notice | Meaning and what to do |
|---|---|---|
| **Empty reply** | yes | Nothing was left after the quote was cut off, and no attachment was accepted. Often a reply written below the quote in a mail program that marks the whole thing as quoted. |
| **Content not accepted** | yes | The text is not a valid comment. |
| **Too large** | yes, when the reply address can be read from the headers | Larger than `MAIL_IN_MAX_MESSAGE_MB`. Logged from its headers only. |
| **Could not be read** | no | The message is malformed, or more complex than Specivo accepts (over 100 parts, nested more than 10 deep, or more than 256 KB of headers). |
| **Unreadable in the mailbox** | no | An IMAP message that could not be fetched in 3 runs. It stays in the mailbox, marked read. |
| **Already handled** | no | The same reply (same issue and Message-ID, from the same person) was already processed. Mail servers sometimes deliver twice. |

### Automatic mail

These are sorted out before any reply handling and never get an answer.

| Reason | Meaning |
|---|---|
| **Mail loop** | Specivo's own mail came back, or the mail was written from `SMTP_FROM`, a source's address or a reply address. |
| **Bounce** | A delivery failure report (empty sender, `mailer-daemon`, a report message). |
| **Automatic reply** | An out-of-office or other automatic answer (`Auto-Submitted` and similar headers). |
| **Mailing list** | List or bulk mail (`List-Id`, `Precedence: bulk`). |
| **Spam** | Your spam filter marked it (`X-Spam-Flag: YES` or `X-Spam-Status: Yes`). |
| **No handler** | Not a reply to a notification: nothing in Specivo handles it. |

### Technical failures

| Reason | Meaning and what to do |
|---|---|
| **Processing failed** | The reply could not be added because of an error. Retried; see the error on the message's page and the worker log. |
| **System error** | The pipeline itself failed. Retried. |
| **Original message missing** | The raw file disappeared before the message was processed (removed by hand, or a storage problem). |
| **Gave up after retries** | The fifth attempt failed. Fix the cause, then use **Process again**. The person is told to comment on the web. |

### Attachments left out

A reply can be **Processed** with some attachments left out. Its page lists one reason code per
skipped file, without the file names (they are mail content): `too_large` (over
`ATTACHMENT_MAX_SIZE_MB`), `unsupported_type`, `file_limit` (more than 20), `inline` (pictures pasted
into the text), `signature`, `calendar`, `embedded_message`, `tnef` (`winmail.dat`) or `multipart`.
The file names appear only in the mail the person gets about the skipped files.

## Refusal notices

With **Tell people when their reply is refused** on (the default), the person whose reply address was
used gets a short mail for the reasons marked "yes" above. It goes only to their registered address,
never to the address the reply came from, so it cannot be used to probe who has an account. It is
sent only when the reply address verified, the account is active and not locked, and the mail was
not automatic.

The notice has the issue's subject (or "Your reply by email" when the person may no longer see the
issue), one sentence with the reason, the skipped file names if any, and a link to the issue. It is
marked as an automatic reply, so mail programs do not answer it. Each person gets at most
`MAIL_IN_NOTICE_PER_HOUR` (3) notices an hour and `MAIL_IN_NOTICE_PER_DAY` (10) a day; the rest are
dropped, and the log still records the refusal.

## The original message on a comment

A comment that came by mail is marked **via e-mail**. While the raw message is kept, its author and
global administrators also see an **Original message** link under it. An administrator opening
someone else's mail needs a signed-in browser session, and the read is written to the audit log.

## Retention and purging

Two environment variables decide how long mail is kept:

- `MAIL_IN_RAW_RETENTION_DAYS` (30): the raw message as it arrived, with the full text, quotes and
  attachments.
- `MAIL_IN_LOG_RETENTION_DAYS` (400): the line in the log.

A daily job at 02:45 UTC deletes raw files past their retention, removes files that belong to no
message, and deletes log lines past theirs.

**When the raw file goes, the log line keeps only metadata.** It keeps the timestamps, source,
status, reason, size, content hashes, the error class, the authentication verdicts (pass or fail) and
the links to the person, issue and comment. It loses the subject, the Message-ID, the sender and
recipient addresses and names, the attachment file names and the domains in the authentication
results. Lines that never had a raw file (*Too large*, *Unreadable in the mailbox*) are cleared the
same way once they are older than the raw retention. This is always on.

**Purge one source now.** On a source's page, under **Remove data**, **Purge stored raw mail** deletes
the raw files of that source's finished messages at once and frees its storage share. The log lines
stay (cleared as above); messages still waiting keep their files. One click works for about
20 seconds, so a large source may need a second click. The purge is written to the audit log. After
it, those messages can no longer be downloaded or processed again.

**Delete a source.** Its messages stay in the log, without a source.

The log is also what recognises a reply that is sent twice. When a reply's line is deleted while its
reply address could still work, Specivo keeps a small record (who, and a fingerprint of the issue and
Message-ID) until the address has expired.

## Dashboard and alerts

The administration dashboard has an **Incoming mail** tile. It shows *OK*, or counts:

- sources failing (3 failed polls in a row);
- messages that failed this week;
- messages waiting over 15 minutes.

Administrators also get notifications in Specivo when a mail source fails 3 polls in a row, when
messages cannot be processed, and when many replies with invalid reply addresses arrive (more than 50
in 10 minutes; someone may be guessing them).

## What's next

- [Incoming mail](index.md): the settings and the test reply.
- [Security](security.md): what a reply address is worth, and how to revoke addresses.
- [Security audit log](../audit-log.md): the incoming mail events.
