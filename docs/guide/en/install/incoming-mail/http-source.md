---
description: Deliver incoming mail to Specivo over HTTP from your own mail server. Creating an HTTP source, the request it expects and the answers it gives, a Postfix pipe recipe, rotating the secret and proxy settings.
---

# HTTP source with Postfix

An HTTP source is a URL of Specivo that your mail server posts each message to. Use it when you run
your own mail server and can hand a message to a command, as Postfix, Exim and most other servers
can. Mail arrives in Specivo as soon as your server delivers it, with nothing to poll.

## Create the source

1. Open **Admin → Incoming mail → Sources**.
2. Under **Add an HTTP source**, enter a **Name** (for example "Reply mail") and click
   **Add HTTP source**.
3. Specivo shows the source's **URL** and **Secret**. **Copy both now: this is the only time they are
   shown.**

Creating a source needs a signed-in browser session. The URL looks like
`https://tracker.example.com/api/v1/mail/inbound/<token>/`, with your `STEALTH_PREFIX` in front of
`/api` if you use one. The token in the URL names the source; the secret proves that the request comes
from your mail server.

The source's page has the rest of its settings:

- **Source on**: off, the URL refuses every message.
- **Storage share in MB (optional)**: how much raw mail this source may keep at once. Empty means an
  equal share of `MAIL_IN_STORAGE_QUOTA_MB`. When the share is full, the source's new mail is answered
  "try again later" (see below), so your server keeps it queued.
- **Trust its Authentication-Results headers**: off by default for an HTTP source. Turn it on only
  when the mail server in front writes those headers and removes any a sender wrote, and you trust
  everyone who holds the secret: whoever has it can post a message with any header. See
  [Sender checks](index.md#sender-checks).

## What the URL expects

One `POST` per message:

| Part | Value |
|---|---|
| `Authorization` | `Bearer <secret>` |
| `Content-Type` | `message/rfc822` (or `application/octet-stream`) |
| Body | The message exactly as received, headers and body, not encoded |
| `X-Specivo-Envelope-From` | Optional. The envelope sender, in angle brackets: `<alice@example.org>`, and `<>` for a bounce |
| `X-Specivo-Envelope-To` | Optional. The envelope recipient; repeat the header or separate with commas, up to 20 |

Pass the envelope addresses when you can. The envelope recipient is the reply address the mail was
actually delivered to, which may not appear in `To` or `Cc`; an empty envelope sender is the surest
sign of a bounce.

## The answers

The answer depends only on the request, never on what the message says:

| Answer | Meaning | What your server should do |
|---|---|---|
| `202` | Stored | Done |
| `200` | The same message was already received | Done |
| `400` | Empty body, or a bad `Content-Length` | Bounce |
| `401` | Missing or wrong secret (also after a rotation, or when `SECRET_KEY` changed and the secret can no longer be read) | Bounce; fix the secret |
| `404` | Incoming mail is off, or the source is unknown or switched off | Bounce |
| `408` | The body did not arrive within `MAIL_IN_HTTP_READ_SECONDS` | Retry later |
| `413` | Larger than `MAIL_IN_MAX_MESSAGE_MB`; logged from its headers as *Too large* | Bounce |
| `415` | Another `Content-Type` | Bounce; fix the request |
| `429` | Too many requests from your server's address, or the source's hourly budget is spent (the app's answers carry `Retry-After`; the bundled nginx's connection limit does not) | Retry later |
| `503` | Storage quota or the source's share is full, or storage is busy (with `Retry-After: 60`) | Retry later |

Switching incoming mail off answers `404`, which mail servers treat as final: the mail bounces
instead of piling up while it is off.

## Postfix

The recipe below pipes the reply mail to a small script that posts it with `curl` and turns the HTTP
answer into the exit code Postfix expects: `0` delivered, `75` (temporary failure) to keep it queued
and retry, `69` to bounce.

**1. The script**, `/usr/local/bin/specivo-mail-in`:

```sh
#!/bin/sh
# Called by Postfix as: specivo-mail-in SENDER RECIPIENT, with the message on stdin.
URL='https://tracker.example.com/api/v1/mail/inbound/<token>/'

code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 170 \
  --data-binary @- \
  -H @/etc/specivo/mail-in.header \
  -H 'Content-Type: message/rfc822' \
  -H "X-Specivo-Envelope-From: <$1>" \
  -H "X-Specivo-Envelope-To: $2" \
  "$URL") || exit 75

case "$code" in
  2??) exit 0 ;;
  408|429|5??) exit 75 ;;
  *) exit 69 ;;
esac
```

Put the secret in `/etc/specivo/mail-in.header`, as one line `Authorization: Bearer <secret>`, readable
only by the user the pipe runs as, so it never shows in the process list:

```bash
useradd -r -s /usr/sbin/nologin specivo-mail
install -d -m 0750 -o root -g specivo-mail /etc/specivo
printf 'Authorization: Bearer %s\n' '<secret>' > /etc/specivo/mail-in.header
chown root:specivo-mail /etc/specivo/mail-in.header && chmod 0640 /etc/specivo/mail-in.header
chmod 0755 /usr/local/bin/specivo-mail-in
```

Here `specivo-mail` is an unprivileged system user for the pipe. With `null_sender=` empty in the transport below (Postfix writes `MAILER-DAEMON` otherwise), a
bounce's sender is empty and `<$1>` arrives as `<>`.

**2. The transport**, in `/etc/postfix/master.cf`:

```text
specivo   unix  -       n       n       -       8       pipe
  flags=DORq null_sender= user=specivo-mail argv=/usr/local/bin/specivo-mail-in ${sender} ${recipient}
```

The `8` caps the deliveries running at once. Keep it at 8 or less: the bundled nginx accepts at most
8 open deliveries from one address and answers the rest with `429`, which only delays them. The flags
add `Delivered-To`, `X-Original-To` and `Return-Path` headers to the message.

**3. Route the reply addresses to it**, in `/etc/postfix/main.cf`. For a catch-all subdomain
(`{token}@reply.example.com`):

```text
relay_domains = $mydestination, reply.example.com
transport_maps = hash:/etc/postfix/transport
specivo_destination_recipient_limit = 1
```

and in `/etc/postfix/transport`:

```text
reply.example.com    specivo:
```

The recipient limit makes Postfix pipe each recipient on its own, since the script reads one. For
plus-addressing (`reply+{token}@example.com`), set `recipient_delimiter = +` and map the base
address instead: `reply@example.com    specivo:`. Postfix looks up `reply+…@example.com` and falls back
to `reply@example.com`. The address must also be one Postfix accepts for the domain (a local alias or
a virtual address, depending on how the domain is set up).

Then run `postmap /etc/postfix/transport` and `postfix reload`, and send a test reply as described in
[Check the set-up](index.md#check-the-set-up).

If the domain has a spam filter, let it add its `X-Spam-Flag` header before the pipe: mail it marks as
spam is logged and ignored. Mail it rejects never reaches Specivo, which is fine too.

## Rotate the secret

On the source's page, under **URL and secret**, click **Rotate secret**. The new secret is shown once;
the old one stops working at once and the URL stays the same. Put the new secret in
`/etc/specivo/mail-in.header`. Messages that arrive in between get `401` and bounce, so do it at a
quiet time, or switch the source off first (mail then bounces with `404`) and on again after.

Changing `SECRET_KEY` makes every source secret unreadable: each source answers `401` until you
rotate its secret.

## Behind a proxy

The bundled nginx already handles the inbound URL: it accepts bodies up to 101 MB, allows 8 open
deliveries per address, waits up to 180 seconds for Specivo, and cuts the token in its access log to
its first 8 characters.

If you run your own reverse proxy in front, give the `/api/v1/mail/inbound/` location a body limit of
at least `MAIL_IN_MAX_MESSAGE_MB`, a read timeout above `MAIL_IN_HTTP_READ_SECONDS`, and keep the
token out of its access log. The deployment notes in the repository (`docs/deployment.md`) have the
nginx and Caddy lines.

## Limits

| Variable | Default | What it limits |
|---|---|---|
| `MAIL_IN_HTTP_RATE_LIMIT_PER_MINUTE` | `120` | Requests per minute from one client address (needs Valkey and `RATE_LIMIT_ENABLED`) |
| `MAIL_IN_SOURCE_MESSAGES_PER_HOUR` | `600` | Messages per source per hour (needs Valkey and `RATE_LIMIT_ENABLED`) |
| `MAIL_IN_HTTP_READ_SECONDS` | `120` | Time for the whole body to arrive |
| `MAIL_IN_MAX_MESSAGE_MB` | `25` | Largest message |
| `MAIL_IN_STORAGE_QUOTA_MB` | `10240` | Raw mail kept on disk at once, shared by all sources |
| `MAIL_IN_DELIVERY_CONCURRENCY` | `4` | Deliveries stored at once per process; one more waits up to 5 seconds, then gets `503` |

Every refused request is written to the [security audit log](../audit-log.md) as
`mail_in_source_rejected`, at most once a minute per address, reason and source.

## What's next

- [IMAP mailbox](imap-source.md): the other kind of source.
- [Message log and troubleshooting](message-log.md): follow a message after it is stored.
- [Incoming mail](index.md): the settings and the test reply.
