---
description: Let Specivo fetch incoming mail from an IMAP mailbox. The mailbox settings, encryption, what happens to a message after it is fetched, polling, private networks and the test connection codes.
---

# IMAP mailbox

An IMAP source is a mailbox that Specivo logs in to every minute to fetch new mail from one folder.
Use it when the reply address is a mailbox at a mail provider, or on a server you can read but not
pipe from. It needs nothing on the mail server beyond the mailbox itself.

Give Specivo a **mailbox of its own**: it handles every message in the folder, and mail written from
that mailbox's address is dropped as a loop.

## Add the mailbox

1. Open **Admin → Incoming mail → Sources**.
2. Under **Add an IMAP mailbox**, fill in the fields below and click **Add IMAP mailbox**.
3. On the source's page, click **Test connection**. It logs in with the stored settings and opens the
   folder; nothing is fetched.

![An IMAP mailbox source with its server, encryption, folder and after-fetch settings](../../../assets/img/incoming-mail-source-imap.webp)

| Field | Meaning |
|---|---|
| **Name** | Your name for the source, up to 100 characters. |
| **Server** | Host name or IP address, without scheme or port. |
| **Port (optional)** | Empty: `993` with TLS, otherwise `143`. |
| **Encryption** | **TLS from the start** (the default), **STARTTLS** (refused if the server does not offer it; never falls back to plain text) or **None (only on your own network)**. Certificates are checked against the system's trusted authorities and the host name. |
| **User name** | The mailbox login. |
| **Password** | Stored encrypted and never shown again. When you edit the source the field is **New password (optional)**; changing the server, port, encryption or user name asks for the password again. |
| **Folder** | The folder to read, `INBOX` by default. |
| **After fetching a message** | **Mark it read** (the default), **Move it to another folder** or **Delete it from the mailbox**. |
| **Move to folder (only for "Move it")** | Must differ from the folder that is read. |

Like an HTTP source, an IMAP source has **Source on** (off, the mailbox is not polled), a **Storage
share in MB** and **Trust its Authentication-Results headers**. Trust is on by default for a mailbox,
because the provider's receiving server writes those headers; list its authserv-id under **Your
receiving servers** on the settings page (see [Sender checks](index.md#sender-checks)). To find the
id, open a message in that mailbox and read the first word after `Authentication-Results:`.

## How polling works

- Specivo checks each mailbox every `MAIL_IN_POLL_INTERVAL_SECONDS` (60), fetching at most
  `MAIL_IN_POLL_BATCH` (50) messages and spending at most `MAIL_IN_POLL_SOURCE_SECONDS` (60) per mailbox
  per run.
- It reads messages without marking them, and runs the after-fetch action only once the message is
  safely stored. A message that fails to store stays as it was and is fetched again on the next run.
- It remembers the last message it read. If the server renumbers the folder, Specivo reads the whole
  folder again; messages it already has are recognised and skipped.
- A message larger than `MAIL_IN_MAX_MESSAGE_MB` is logged from its headers as *Too large* and only
  marked read, never moved or deleted.
- A message that cannot be read in 3 runs, over at least 6 hours, is passed over: it is marked read,
  stays in the mailbox and is logged as *Unreadable in the mailbox*.
- When the source's hourly budget (`MAIL_IN_SOURCE_MESSAGES_PER_HOUR`) is spent, the mailbox waits for
  the next hour; that is not a failure.
- After 3 failed polls in a row, the source shows **Failing**, administrators get an alert, and it
  backs off up to once an hour. Network and server refusals never count against a message.

The source's page shows **Last success**, **Last poll**, **Failures in a row**, **Stored mail** and
**Last error**. To poll one mailbox now, even while it backs off, run on the API container:

```bash
python -m specivo.cli.inbound_mail poll --source "Reply mailbox"
```

## Mail servers on your own network

To protect your internal services, Specivo connects only to public addresses: it looks up the host
right before each connection, refuses a private, loopback, link-local or reserved address, and
connects to the address it checked. Encryption **None** is refused for a public server.

For a mail server on your own network (on the LAN, or a container on the same compose network), set
this in `.env` and restart the worker:

```bash
MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS=true
```

TLS still checks the certificate against the host name you entered. This is a server setting on
purpose: an administrator cannot point the poller at internal addresses from the web page.

## Test connection results

**Test connection** answers *Connected. The folder holds N messages. Nothing was fetched.*, or
*The connection failed:* followed by what went wrong. The same text is the source's **Last error**
when a poll fails. The common ones:

| The message says | What to do |
|---|---|
| Host not found | Check the **Server** name. |
| … is a private or reserved address | The server is on your own network. See [Mail servers on your own network](#mail-servers-on-your-own-network). |
| Plain-text IMAP (tls 'none') is only for an internal mail server | Choose **TLS from the start** or **STARTTLS**. |
| … did not finish connecting in the time allowed | A firewall drops the connection, or the port is wrong. The wait is `MAIL_IN_IMAP_TIMEOUT_SECONDS` (30). |
| … did not answer as an IMAP server | Wrong port, or the encryption does not match the port (TLS on 993, STARTTLS on 143). |
| A TLS or certificate error | The certificate is not trusted or does not match the host name, or the server offers no STARTTLS. |
| Login failed: the server refused the user name or password | Check both. Some providers need an app password, or IMAP turned on for the mailbox. |
| Opening the folder … failed | The **Folder** does not exist, or the user may not read it. |
| The password contains control characters, which IMAP cannot send | Use another password. |
| The user name or password is not ASCII, and the server offers no AUTH=PLAIN to send it | Use an ASCII password, or a server that offers AUTH=PLAIN. |

When `SECRET_KEY` changed, the stored password can no longer be read: enter it again.

## Limits

| Variable | Default | Meaning |
|---|---|---|
| `MAIL_IN_POLL_INTERVAL_SECONDS` | `60` | Time between polls, `10` to `3600` |
| `MAIL_IN_POLL_BATCH` | `50` | Most messages per mailbox per run |
| `MAIL_IN_POLL_SOURCE_SECONDS` | `60` | Time budget per mailbox per run |
| `MAIL_IN_IMAP_TIMEOUT_SECONDS` | `30` | Timeout of each network step |
| `MAIL_IN_IMAP_COMMAND_SECONDS` | `300` | Longest time one IMAP command may take |
| `MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS` | `false` | Allow mail servers on private addresses |

## What's next

- [HTTP source with Postfix](http-source.md): deliver mail from your own mail server instead.
- [Message log and troubleshooting](message-log.md): follow the fetched messages.
- [Incoming mail](index.md): the settings and the test reply.
