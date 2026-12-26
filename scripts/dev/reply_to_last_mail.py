#!/usr/bin/env -S uv run python
"""Reply to the newest caught notification mail through the HTTP mail source (dev stack only).

Reads the newest message with a ``Reply-To`` header from the dev mail catcher
(MailHog, profile ``mailhog`` in ``docker-compose.dev.yml``; Mailpit's API
works too), builds a reply to its ``Reply-To`` address with ``In-Reply-To``
and ``References`` set from the notification, and POSTs it as
``message/rfc822`` to an HTTP mail source, the way an MTA would.

Usage (from the repository root, with the dev stack up and an HTTP mail source
added on the admin page, Administration > Incoming mail)::

    export SPECIVO_MAIL_SOURCE_SECRET='<the source secret>'
    uv run python scripts/dev/reply_to_last_mail.py \\
        --source-url 'http://localhost:8030/api/v1/mail/inbound/<source token>/' \\
        --body 'Thanks, that works.'

    # Look at the reply without sending it:
    uv run python scripts/dev/reply_to_last_mail.py --source-url ... --dry-run

Options:

- ``--source-url``: the HTTP source URL shown on the admin page (required).
- ``--secret``: the source's bearer secret; default ``$SPECIVO_MAIL_SOURCE_SECRET``.
- ``--from``: the reply's sender; default the notification's ``To`` (its recipient).
- ``--body``: the reply text; the notification's text follows it as a quote
  unless ``--no-quote`` is given.
- ``--catcher-url``: the mail catcher; default ``http://localhost:8025``.
- ``--dry-run``: print the reply instead of posting it.

It prints the HTTP status and the response body. The reply address, the reply
token, the source URL token and the secret are never printed: each shows as ``***``.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterable
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses, make_msgid, parseaddr

import httpx

DEFAULT_CATCHER_URL = "http://localhost:8025"
SECRET_ENV = "SPECIVO_MAIL_SOURCE_SECRET"  # noqa: S105 - the name of an environment variable
#: Messages read from the catcher when looking for the newest notification.
SCAN_LIMIT = 50
_TIMEOUT = 15.0
# A reply token (45 base32 characters) wherever it appears: the address, References, the body.
_TOKEN = re.compile(r"(?<![A-Za-z2-7])[A-Za-z2-7]{45}(?![A-Za-z2-7])")
_SOURCE_TOKEN = re.compile(r"(/mail/inbound/)[^/?#]+")
_QUOTE_LINES = 40


class ScriptError(Exception):
    """A problem worth one line on stderr, not a traceback."""


# ---------------------------------------------------------------------------
# Building the reply (pure)
# ---------------------------------------------------------------------------


def parse_message(raw: bytes) -> EmailMessage:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if not isinstance(message, EmailMessage):  # pragma: no cover - the policy's factory is EmailMessage
        raise ScriptError("the catcher returned something that is not a message")
    return message


def _first_address(value: str | None) -> str | None:
    for _name, address in getaddresses([value or ""]):
        if "@" in address:
            return address
    return None


def _body_text(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain",))
    if part is None:
        return ""
    try:
        return str(part.get_content())
    except LookupError, UnicodeError:
        return ""


def _quote(notification: EmailMessage) -> str:
    lines = _body_text(notification).strip().splitlines()[:_QUOTE_LINES]
    sender = str(notification.get("From", "Specivo"))
    date = str(notification.get("Date", "")).strip()
    intro = f"On {date}, {sender} wrote:" if date else f"{sender} wrote:"
    return "\n".join([intro, *(f"> {line}" if line else ">" for line in lines)])


def _references(notification: EmailMessage) -> list[str]:
    found = re.findall(r"<[^<>\s]+>", str(notification.get("References", "")))
    message_id = str(notification.get("Message-ID", "")).strip()
    if message_id:
        found.append(message_id)
    return list(dict.fromkeys(found))


def build_reply(raw_notification: bytes, *, body: str, sender: str | None = None, quote: bool = True) -> EmailMessage:
    """The reply a mail client would send to *raw_notification*: to its ``Reply-To``, threaded under it."""
    notification = parse_message(raw_notification)
    reply_to = _first_address(str(notification.get("Reply-To", "")))
    if reply_to is None:
        raise ScriptError("the notification has no Reply-To address (is reply by email switched on?)")
    from_address = sender or _first_address(str(notification.get("To", "")))
    if from_address is None:
        raise ScriptError("the notification has no To address; pass --from")
    subject = str(notification.get("Subject", "")).strip()
    reply = EmailMessage()
    reply["From"] = from_address
    reply["To"] = reply_to
    reply["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    reply["Date"] = formatdate(localtime=False, usegmt=True)
    reply["Message-ID"] = make_msgid(domain=parseaddr(from_address)[1].rpartition("@")[2] or "example.com")
    message_id = str(notification.get("Message-ID", "")).strip()
    if message_id:
        reply["In-Reply-To"] = message_id
    if references := _references(notification):
        reply["References"] = " ".join(references)
    text = body.rstrip() + "\n"
    if quote:
        text += "\n" + _quote(notification) + "\n"
    reply.set_content(text)
    return reply


def redact(text: str, secrets: Iterable[str | None] = ()) -> str:
    """*text* with every reply token, every given secret and a source URL's token shown as ``***``."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    text = _SOURCE_TOKEN.sub(r"\1***", text)
    return _TOKEN.sub("***", text)


def reply_address(reply: EmailMessage) -> str:
    return _first_address(str(reply.get("To", ""))) or ""


# ---------------------------------------------------------------------------
# The mail catcher and the HTTP source
# ---------------------------------------------------------------------------


def _mailhog_raws(client: httpx.Client, base: str) -> list[bytes] | None:
    """MailHog's newest messages, newest first; None when the catcher is not MailHog."""
    response = client.get(f"{base}/api/v2/messages", params={"start": 0, "limit": SCAN_LIMIT})
    if response.status_code == 404:
        return None
    response.raise_for_status()
    items = response.json().get("items") or []
    return [str((item.get("Raw") or {}).get("Data", "")).encode("utf-8", "surrogateescape") for item in items]


def _mailpit_raws(client: httpx.Client, base: str) -> list[bytes]:
    response = client.get(f"{base}/api/v1/messages", params={"limit": SCAN_LIMIT})
    response.raise_for_status()
    raws = []
    for item in response.json().get("messages") or []:
        raw = client.get(f"{base}/api/v1/message/{item['ID']}/raw")
        raw.raise_for_status()
        raws.append(raw.content)
    return raws


def newest_notification(client: httpx.Client, catcher_url: str) -> bytes:
    """The raw bytes of the newest caught message that has a ``Reply-To`` header."""
    base = catcher_url.rstrip("/")
    raws = _mailhog_raws(client, base)
    if raws is None:
        raws = _mailpit_raws(client, base)
    for raw in raws:
        if parse_message(raw).get("Reply-To"):
            return raw
    raise ScriptError(f"no caught message with a Reply-To among the newest {SCAN_LIMIT}")


def post_reply(client: httpx.Client, source_url: str, secret: str, reply: EmailMessage) -> httpx.Response:
    headers = {
        "Content-Type": "message/rfc822",
        "Authorization": f"Bearer {secret}",
        "X-Specivo-Envelope-From": parseaddr(str(reply["From"]))[1],
        "X-Specivo-Envelope-To": reply_address(reply),
    }
    return client.post(source_url, content=reply.as_bytes(policy=policy.SMTP), headers=headers)


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Reply to the newest caught notification through the HTTP source.")
    parser.add_argument("--source-url", required=True, help="the HTTP mail source URL (admin page)")
    parser.add_argument(
        "--secret", default=os.environ.get(SECRET_ENV), help=f"the source secret (default ${SECRET_ENV})"
    )
    parser.add_argument("--from", dest="sender", help="the reply's sender (default: the notification's To)")
    parser.add_argument("--body", default="Thanks, this is a reply sent by email.", help="the reply text")
    parser.add_argument("--no-quote", action="store_true", help="leave the quoted notification out")
    parser.add_argument("--catcher-url", default=DEFAULT_CATCHER_URL, help=f"default {DEFAULT_CATCHER_URL}")
    parser.add_argument("--dry-run", action="store_true", help="print the reply instead of posting it")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    if not args.dry_run and not args.secret:
        print(f"error: pass --secret or set {SECRET_ENV}", file=sys.stderr)
        return 2
    secrets = (args.secret,)
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            raw = newest_notification(client, args.catcher_url)
            reply = build_reply(raw, body=args.body, sender=args.sender, quote=not args.no_quote)
            hidden = (*secrets, reply_address(reply))
            if args.dry_run:
                print(redact(reply.as_string(), hidden))
                return 0
            response = post_reply(client, args.source_url, args.secret, reply)
    except ScriptError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"error: {type(exc).__name__}: {redact(str(exc), secrets)}", file=sys.stderr)
        return 1
    print(f"POST {redact(args.source_url, secrets)} -> {response.status_code}")
    print(redact(response.text, hidden))
    return 0 if response.is_success else 1


if __name__ == "__main__":
    sys.exit(main())
