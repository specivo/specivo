---
description: Set up incoming mail so people can answer issue notifications by e-mail. Prerequisites, choosing the reply address template, adding a source, the settings page, sender checks, projects, and how to check the set-up with a test reply.
---

# Incoming mail

Specivo can receive mail. Today it uses that for one thing: **replies to issue notifications**. Each
notification carries a reply address made for its recipient and its issue; when the person answers,
the answer becomes a comment on the issue, posted as them. What people see is described in
[Replying by e-mail](../../notifications/reply-by-email.md).

Specivo does not run a mail server. Your own mail system receives the mail and hands it over through
a **source**:

- an [HTTP source](http-source.md): your mail server (Postfix, for example) posts each message to a
  URL of Specivo;
- an [IMAP mailbox](imap-source.md): Specivo logs in to a mailbox every minute and fetches new mail.

Every message is written to the [message log](message-log.md). Automatic mail (bounces,
out-of-office replies, mailing lists, spam your filter flagged, Specivo's own mail coming back) is
logged and ignored before anything acts on it. A reply is checked and turned into a comment, or
refused with a reason you can read in the log.

Incoming mail is off until you turn it on. Nothing is stored or processed before that.

![The Settings tab of Admin, Incoming mail](../../../assets/img/incoming-mail-settings.webp)

## Before you start

- **Outgoing mail works.** Notifications are sent through [SMTP](../configuration.md#email-smtp),
  and people need the notifications to reply to.
- **`APP_URL` is the public address** of Specivo. The settings page warns when it is a local one.
- **The background worker and `celery-beat` run.** They process the mail, poll IMAP mailboxes and
  run the daily clean-up. If you run your own beat scheduler, schedule the inbound mail tasks listed
  under [Incoming mail](../configuration.md#incoming-mail) in the configuration page.
- **Valkey is reachable.** Refusal notices are counted there, and a notice is dropped while Valkey
  is down. The per-minute limit of HTTP sources and the hourly budget of each source also need
  `RATE_LIMIT_ENABLED` on. The reply limits per person and per issue are counted in the database.
- **A mail address you control for replies**, which your mail system delivers to one of the sources.
  It must not be the address notifications are sent from (`SMTP_FROM`) and must not be anybody's
  mailbox. See the next section.

## Choose the reply address template

Every notification gets its own reply address, built from one template with `{token}` in it. The
token is a 45-character code that names the recipient and the issue and is signed with a key derived
from `SECRET_KEY`. Specivo puts the address in the notification's `Reply-To` header, so mail programs
answer to it.

You write the template in the **Reply address template** field. The rules: one address, plain ASCII,
at most 254 characters, `{token}` exactly once and before the `@`. Under the field the page shows an
example address and its length.

There are two workable shapes:

| Shape | Example | What your mail system needs | Trade-offs |
|---|---|---|---|
| **Plus-addressing** (subaddress) | `reply+{token}@example.com` | One mailbox or alias `reply@example.com` that also takes `reply+anything@example.com`. Postfix does this with `recipient_delimiter = +`; most hosted mailboxes do it out of the box. | The easiest. Works with one IMAP mailbox. The address is long (about 70 characters). |
| **Catch-all subdomain** | `{token}@reply.example.com` | A subdomain whose every address is delivered to Specivo: an MX record for `reply.example.com` and a catch-all route or mailbox for it. | Nothing else ever arrives at that subdomain, so it stays clean. Needs DNS and a mail route of its own. |

A plain address without `{token}` is refused: the token is what proves who is replying.

Things to keep in mind whatever you choose:

- **Use a dedicated address.** The template, and the address it becomes without the token
  (`reply@example.com` in the first example), must not be `SMTP_FROM` or a person's address. Specivo
  refuses such a template, because replies (which act as the person) and bounces would land in that
  mailbox.
- **Keep the mailbox for Specivo alone.** Mail written *from* `SMTP_FROM`, from a source's own
  address or (with plus-addressing) from a reply address is dropped as a mail loop. Specivo's own
  mail that comes back is recognised by its headers whatever the template.
- **Do not let a spam filter or forwarding rule rewrite the recipient.** If it does, Specivo can
  still find the token in the `References` header of the reply, but the recipient address is the
  first place it looks.

## Add a source

Add the source before you turn replies on, so the first replies have somewhere to go. Under
**Admin → Incoming mail → Sources**:

- **Add an HTTP source** when you run your own mail server and can pipe mail to a command. See
  [HTTP source with Postfix](http-source.md).
- **Add an IMAP mailbox** when the reply address is a mailbox at a mail provider or on a server you
  can only read with IMAP. See [IMAP mailbox](imap-source.md).

You can have several sources, of both kinds. Each one keeps the raw mail of its messages within its
share of the storage quota.

## Turn it on

Open **Admin → Incoming mail → Settings**. Only global administrators see it, saving needs a signed-in
browser session (an API key cannot change it), and every save is written to the
[security audit log](../audit-log.md) with the old and new values.

1. Under **Intake**, tick **Accept incoming mail**.
2. Under **Replies to notifications**, tick **Let people reply to issue notifications by e-mail** and
   enter the **Reply address template**.
3. Choose **Projects take part unless they say otherwise**:
   - **No: each project switches replies on** (the default): nothing changes for a project until a
     project manager turns replies on in its settings.
   - **Yes: each project may switch replies off**: every project takes part unless it opts out.
4. Under **Checking the sender**, enter **Your receiving servers** if your mail server writes
   `Authentication-Results` headers (see [Sender checks](#sender-checks)).
5. Click **Save settings**. The next notification carries a reply address.

The page shows warnings that do not stop a save: replies on but no template, no receiving server
named, a relaxed From check, and a local `APP_URL`.

### Projects

Each project has a **Replies by e-mail** section in **Settings → General**, with three choices:
**Follow the instance default** (it shows what the default is now), **On** and **Off**. Changing it
needs the **Manage project settings** permission and is written to the audit log. While replies are off for the
whole instance, the section says so and the choice has no effect.

![The Replies by e-mail section of a project's settings](../../../assets/img/incoming-mail-project-settings.webp)

### Who gets a reply address

A notification carries a reply address only when all of these hold:

- incoming mail and replies are on, and a valid template is set;
- replies are on for the issue's project;
- the recipient is an active person (not a service account) who is not locked out, and has the **Add
  comments** permission in the project;
- the mail contains no private note.

Each recipient gets their own address. A reply is checked again when it arrives: the account must
still be active, the issue must still be visible to them, and they must still be allowed to comment.

## Sender checks

The reply address alone names the person. Two settings under **Checking the sender** add a second
check.

**From address of a reply**:

| Choice | What happens |
|---|---|
| **Must be the person's own address** (default) | The single address in the reply's `From` must be the person's account e-mail (letter case does not matter). Otherwise the reply is refused as *Sender doesn't match* and the person gets a notice. This stops an honest third party who received a forwarded notification. |
| **Accept another address, and log it** | The reply is accepted, and the log marks the mismatch. |
| **Do not compare** | `From` is not looked at. Anyone who obtains a reply address can comment until it expires. |

**Authentication-Results headers**. Your receiving mail server checks SPF, DKIM and DMARC for every
message from the internet and can record the verdict in an `Authentication-Results` header that starts
with its own name (its *authserv-id*, often the server's host name, such as `mx.example.com`).
Specivo reads that verdict only when:

- the server's authserv-id is listed in **Your receiving servers** (comma-separated, up to 20);
- the source the message came through has **Trust its Authentication-Results headers** on (on by
  default for IMAP mailboxes, off for HTTP sources);
- the header is the top-most one with a listed id. Copies further down, or with another id, are
  ignored. Your server must also remove any header with its id that a sender wrote into the mail.
  Check this for your filter (rspamd, OpenDKIM/OpenDMARC milters, or your mail provider) before you
  list its id.

With no receiving server listed, no header is trusted: **Refuse a reply whose trusted header fails**
then never refuses, and **Require a passing header** refuses every reply.

| Choice | What happens |
|---|---|
| **Refuse a reply whose trusted header fails** (default) | When a trusted header is there, the reply is refused as *Sender check failed* unless the header shows a pass aligned with the `From` domain (the same pass as below). So `dmarc=fail`, `dmarc=none` with an SPF or DKIM pass for another domain, a `temperror` with no aligned pass, and a header with no results at all (`mx.example.com; none`) all refuse it, and so does a header from a listed server that Specivo cannot read. Mail with no trusted header (none written by a listed server, or through a source that does not trust the header) is not refused by this check. |
| **Require a passing header** | The reply is refused unless a trusted header shows a pass aligned with the `From` domain: `dmarc=pass`, or `dkim=pass` or `spf=pass` for that domain. Mail without an aligned pass (for example from a domain with no DMARC record whose DKIM signature and SPF check do not match the `From` domain), and mail through sources that do not trust the header, is refused. |
| **Ignore them** | Headers are not read. |

A reply whose `From` matches and whose header shows an aligned pass is recorded as verified
(`capability_verified` on the message's page). See [Security](security.md) for what these checks can and cannot prove.

## Reply address lifetime

**Reply address lifetime (days)** (default `90`, `0` for never) sets how long a reply address works,
counted in whole days from the notification. One day of clock difference is allowed.

The lifetime is capped by the message log: it plus two days must fit within
`MAIL_IN_LOG_RETENTION_DAYS` (400 by default), shown next to the field. The log is what stops the same
reply being posted twice; a reply mail captured by someone could otherwise be sent again while its
address still works. For a lifetime of `0`, Specivo keeps a small record of each reply (who, and a
fingerprint of the issue and Message-ID, nothing else) for as long as the instance runs, so a replay is still
caught.

A shorter lifetime limits how long a leaked notification can be used. People who answer old
notifications get an *expired* notice and can comment on the web.

## Check the set-up

1. **Send yourself a notification.** As a test user in a project with replies on, have someone
   comment on an issue you watch, or have another account assign one to you.
2. **Look at the mail.** It ends with **Reply to this e-mail to add a comment.**, and its headers have
   `Reply-To: "Specivo ACME-12" <reply+…@example.com>` and a `References` entry starting with
   `<specivo-reply.`. No reply address means one of the conditions in
   [Who gets a reply address](#who-gets-a-reply-address) is not met.
3. **Reply** from the account's own address with a line of text.
4. **Open Admin → Incoming mail → Messages.** The reply shows up as **Waiting**, then **Processed**,
   with the issue in the **Became** column. For an HTTP source it appears within seconds; an IMAP
   mailbox is read every minute. The comment is on the issue, marked **via e-mail**.
5. **If it does not appear**, look at the source on the **Sources** tab (its health and last error),
   and read the reason of the message in the log: [Reasons](message-log.md#reasons) explains each one.

To feed a saved message in by hand, for example from a mail you exported, use the command line on
the API container:

```bash
python -m specivo.cli.inbound_mail ingest reply.eml --source "Reply mailbox" --wait
```

It runs the same checks as a source. The exit code is `0` when the message was stored (or already
received), `1` when the delivery itself was refused (incoming mail off, source unknown or off,
storage full) or failed, and `2` when `--wait` ran out of time. A reply the checks refuse still exits
`0`; with `--wait` the command prints the outcome, for example `Outcome: rejected (...)`. Without
`--source`, the message's `Authentication-Results` headers are ignored unless you add
`--trust-auth-results`.

## Settings reference

The settings on **Admin → Incoming mail → Settings**:

| Setting | Default | Meaning |
|---|---|---|
| **Accept incoming mail** | off | Off: HTTP sources refuse every message, no mailbox is polled, nothing is processed. |
| **Tell people when their reply is refused** | Yes | Send the token owner a short notice when a reply is refused or attachments were left out. See [Refusal notices](message-log.md#refusal-notices). |
| **Let people reply to issue notifications by e-mail** | off | Notifications carry reply addresses. |
| **Reply address template** | empty | See [Choose the reply address template](#choose-the-reply-address-template). |
| **Projects take part unless they say otherwise** | No | The default of each project's **Replies by e-mail** choice. |
| **Reply address lifetime (days)** | `90` | `0` to `3650`; `0` never expires. Lifetime plus 2 days must fit in `MAIL_IN_LOG_RETENTION_DAYS`. |
| **From address of a reply** | Must be the person's own address | See [Sender checks](#sender-checks). |
| **Authentication-Results headers** | Refuse a reply whose trusted header fails | See [Sender checks](#sender-checks). |
| **Your receiving servers (optional)** | empty | The authserv-ids whose headers are trusted. |
| **Key generation** | `1` | Raise by one to stop every reply address sent so far. See [Revoking reply addresses](security.md#revoking-reply-addresses). |
| **Previous generation works until (optional)** | empty | Grace end for the previous generation, in your time zone. |

The server-side limits (message size, storage, retention, rates, polling) are environment variables,
listed under [Incoming mail](../configuration.md#incoming-mail) in the configuration page.

## What's next

- [HTTP source with Postfix](http-source.md): pipe mail from your own mail server.
- [IMAP mailbox](imap-source.md): let Specivo poll a mailbox.
- [Message log and troubleshooting](message-log.md): statuses, reasons, retention and purging.
- [Security](security.md): what a reply address is worth, and how to revoke addresses.
- [Replying by e-mail](../../notifications/reply-by-email.md): the page for your users.
