---
description: What a reply address proves and what it is worth to an attacker, what Specivo authenticates and what it does not, the controls that bound a leaked address, revoking one person's reply addresses and rotating the key generation.
---

# Security of replies by e-mail

A reply by e-mail posts a comment **as a person**. This page says plainly what lets Specivo do
that, what can go wrong, and what limits the damage.

## What Specivo trusts

Everything in a mail is written by its sender: `From`, `Subject`, `Message-ID`, `In-Reply-To`,
`References` and any `X-` header can hold whatever the sender likes. Specivo uses none of them to
decide who is replying.

**The reply address is the credential.** Each notification's reply address holds a token that names
one person and one issue, signed with a key derived from `SECRET_KEY`. Nobody can make a valid token
without that key, and guessing one is not practical (the signature is 96 bits). Only someone who
received the notification, or saw its reply address, can reply to it.

Two checks are added on top (see [Sender checks](index.md#sender-checks)):

- **The `From` address** must be the person's own, by default. This stops an honest third party who
  got a forwarded notification. It does not stop a forger: `From` can be faked.
- **Your receiving server's verdict** (DMARC, DKIM, SPF in an `Authentication-Results` header), when
  you configure it. When your server wrote a verdict, the reply needs a pass aligned with the `From`
  domain. A forger normally cannot make your server record one for a domain that did not send the
  mail: DMARC fails for a domain that publishes DMARC, and for one that does not, the forger's own SPF
  or DKIM pass names their domain, not the person's. (The exception is a sending service that the
  person's domain authorizes in its SPF record and that the forger can use too.) It proves the
  *domain*, though, not the person: two colleagues on one company domain look the same.

And always, at the moment the reply is processed: the account must be active and not locked, the issue
must still be visible to the person, the project must take replies, and the person must still have
the **Add comments** permission. A reply can never do more than the person can do on the web, and only
one thing: add a comment to that one issue.

## What a leaked reply address allows

A reply address leaks when a notification is forwarded, copied to someone with **Reply all**, kept in
a shared mailbox or a mailing-list archive, or read by someone who got into the person's mailbox.

Whoever has it can:

- add **comments** (with attachments) **to that one issue**, in the person's name;
- until the address **expires**, the person's addresses are **revoked**, or the key generation moves
  on.

They cannot read the issue, open other issues, change fields, or reach any other part of Specivo. With
the default **Must be the person's own address**, they also have to fake the person's `From` address,
and when your server's verdict is trusted, a faked `From` gets no aligned pass and is refused.

The controls that bound it:

| Control | Where |
|---|---|
| One person, one issue, comments only | Built in |
| Expiry, 90 days by default | **Reply address lifetime** on the settings page |
| `From` must match | **From address of a reply** |
| A trusted verdict without an aligned pass refuses the reply | **Authentication-Results headers** and **Your receiving servers** |
| At most 30 replies an hour per person and 60 per issue | `MAIL_IN_REPLY_USER_PER_HOUR`, `MAIL_IN_REPLY_ISSUE_PER_HOUR` |
| The person is told when a reply from another address is refused | **Tell people when their reply is refused** |
| The comment is marked **via e-mail**, and the original can be opened | On the issue |
| Revoking one person's addresses, or all of them | See below |
| Replies are recorded in the audit log | `mail_reply_accepted`, `mail_reply_rejected` |

A captured genuine reply cannot simply be sent again: the same message for the same issue is
recognised and ignored for as long as the message log keeps it, which is why the reply address
lifetime cannot be longer than the log retention.

## What this does not protect against

- **Someone with access to the person's mailbox** can reply as them on issues with unexpired
  addresses. That access already lets them reset the person's password.
- **With From checks off and no trusted `Authentication-Results`**, anyone who obtains a reply address
  can comment until it expires.
- **A colleague on the same mail domain** who obtains a reply address and can fake addresses inside
  that domain passes both checks. Expiry, revocation and the **via e-mail** mark are what is left.
- **Your mail provider** sees every notification, and so every reply address. That is no more than it
  already sees.

## Mail never answered

Specivo never sends mail to an address taken from an incoming message. A refusal notice goes to the
person's registered address, and only when the reply address verified. Mail to an invalid address
gets no answer, and an HTTP source answers the same whatever the message says. Nobody can use
incoming mail to find out which accounts exist.

## Revoking reply addresses

### One person

Open **Admin → Users**, then the person, and under **Reply addresses** click **Revoke reply
addresses**. Every reply address in the notifications they received so far stops working at once;
notifications sent afterwards carry new ones. It cannot be undone, and it is written to the audit
log. Use it when someone else may read the person's mailbox or forwarded mail.

![The Reply addresses card on a user's administration page](../../../assets/img/incoming-mail-user-revoke.webp)

The same happens on its own when the person changes their e-mail address, resets their password, is
made to change it, signs out everywhere, or is deactivated, and when single sign-on or SCIM changes
their address or signs them out. Locking an account only pauses its replies: they work again when it
is unlocked.

People cannot revoke their own addresses from their profile; they ask an administrator, or sign out
everywhere.

### Everyone

On the settings page, under **Reply address keys**, raise **Key generation** by one and save. Every
reply address sent so far stops working. To give people time, set **Previous generation works
until**: the addresses of the previous generation keep working until then, in your time zone. Leave
it empty and they stop at once.

Moving by more than one, or back, asks you to confirm, because it ends every older address at once
with no grace period (and moving back makes revoked addresses work again). Use a new generation when
reply addresses may have leaked on a large scale, for example from a mailing-list archive.

Changing `SECRET_KEY` also ends every reply address, and makes every HTTP source secret and IMAP
password unreadable: rotate or enter them again afterwards.

## Sources

A source can only deliver mail; every message still needs a valid reply address to do anything.

- An **HTTP source's secret** and an **IMAP password** are stored encrypted, never shown again (the
  secret only once, when it is made or rotated) and can be rotated. Whoever holds an HTTP secret can post any message,
  including a forged `Authentication-Results` header. That is why HTTP sources do not trust those
  headers by default.
- Specivo's logs never hold a secret, a reply address or message content. The token in an HTTP
  source's URL is cut to its first 8 characters in the app log and the bundled nginx log.
- IMAP connects only to public addresses unless you allow private networks (see
  [IMAP mailbox](imap-source.md#mail-servers-on-your-own-network)).
- Messages are parsed with limits on size, parts, nesting and header length. Attachments follow the
  same rules as web uploads; archives are never unpacked and remote images never fetched. HTML mail is
  turned into text, and the comment is rendered like any other comment.

## Audit events

The [security audit log](../audit-log.md) records:

| Event | When |
|---|---|
| `mail_in_settings_changed` | The settings page was saved (old and new values) |
| `mail_source_created`, `mail_source_updated`, `mail_source_secret_rotated`, `mail_source_deleted` | A source was changed |
| `mail_source_raw_purged` | A source's stored mail was purged |
| `mail_in_source_rejected` | An HTTP source refused a request |
| `mail_reply_accepted`, `mail_reply_rejected` | A reply became a comment, or was refused |
| `mail_reply_addresses_revoked` | A person's reply addresses were revoked |
| `project_reply_by_email_changed` | A project's **Replies by e-mail** choice changed |
| `inbound_message_raw_read` | An administrator downloaded a raw message or opened someone's original message |
| `inbound_message_reprocessed` | **Process again** was used |
| `inbound_mail_purged` | The daily clean-up ran (counts only) |

## What's next

- [Incoming mail](index.md): the settings and the test reply.
- [Message log and troubleshooting](message-log.md): reasons and retention.
- [Replying by e-mail](../../notifications/reply-by-email.md): what your users read.
