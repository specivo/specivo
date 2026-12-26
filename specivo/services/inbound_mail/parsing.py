"""Reading a raw message: the header block for intake, and the :class:`ParsedMail` handlers get.

Two entry points:

- :func:`read_headers` reads only the header block (at most
  :data:`HEADER_BLOCK_MAX` bytes), for :func:`specivo.services.inbound_mail.intake.accept`:
  the dedupe key and the fields shown in the message log. It never fails: a
  header it cannot read is left empty.
- :func:`parse_mail` parses the whole message for the pipeline and raises
  :class:`UnparseableMailError` when it cannot.

Sender-controlled size is cut before anything parses it: intake reads at
most :data:`HEADER_BLOCK_MAX` bytes of the header block, a header value read
here at most :data:`HEADER_VALUE_MAX` characters (a longer one reads as absent),
an address header at most :data:`RECIPIENTS_MAX` addresses, and control
characters never reach a stored value. The header values read here go
through the linear :mod:`email.utils` and :mod:`email.header` parsers, never the lazy ``policy.default`` header objects.
Raw 8-bit header bytes and encoded words in charsets that are not mail
charsets never become lone surrogates (:mod:`.charsets`). :func:`parse_mail`
parses with :mod:`.bounded_parser`, which refuses a message over its part,
nesting, header or line limits as it parses, in every part.
Further body limits (decoded size, charset fallbacks of parts) belong here
too; callers depend only on the two functions and :class:`ParsedMail`.

Values read here come from the sender and are **not trusted**: ``from_address``
is what the mail says, never proof of who sent it.

Handlers and the classifier read headers through :class:`ParsedMail` (its
fields and :attr:`ParsedMail.headers`), never through ``message[...]``: that
would go back to the lazy ``policy.default`` header objects and skip the
cleaning done here. ``message`` stays available for the body and attachment
helpers (:mod:`.reply_text`, :mod:`.attachments`), which walk the parts.
"""

from __future__ import annotations

import email.policy
import hashlib
import re
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.parser import BytesHeaderParser
from email.utils import getaddresses

from specivo.models.inbound_mail import ADDRESS_MAX, MESSAGE_ID_MAX, NAME_MAX, SUBJECT_MAX
from specivo.services.inbound_mail.auth_results import UNTRUSTED, AuthResults
from specivo.services.inbound_mail.bounded_parser import HEADER_VALUE_MAX, MailLimitError, parse_bounded
from specivo.services.inbound_mail.charsets import ASCII_SPACE, UNREADABLE, from_wire, mail_codec, strip_surrogates

#: The largest header block read; intake ignores the rest of a longer one, :func:`parse_mail` refuses it.
HEADER_BLOCK_MAX = 256 * 1024
#: Addresses (and ``References`` ids) read per header, and header lines of one name read.
RECIPIENTS_MAX = 50
_BLANK_LINE = re.compile(rb"\r?\n\r?\n")
_ANGLE = re.compile(r"<([^<>]*)>")
# C0 and C1 controls, line and paragraph separators, and the bidi marks, embeddings,
# overrides and isolates that could make a stored name or subject read as something else.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]+")


class UnparseableMailError(ValueError):
    """The message cannot be parsed."""


@dataclass(frozen=True, slots=True)
class MailHeaders:
    """What intake reads from the header block. Every field is cut to its column."""

    message_id: str | None
    from_address: str | None
    from_name: str | None
    subject: str | None


@dataclass(frozen=True, slots=True)
class HeaderView:
    """The top-level headers of a message, in order from the top, as the sender wrote them.

    Names are lower-cased. Each value is decoded from the wire (8-bit bytes as
    UTF-8), every run of ASCII white space (folding included) turned into one
    space, every other control, non-ASCII white space or zero-width character
    into U+FFFD (never a new word break), and
    cut to :data:`HEADER_VALUE_MAX`; encoded words are **not** decoded (a
    machine-readable header has none). A header present with an empty value
    reads as ``""``, so presence and value stay apart.
    """

    items: tuple[tuple[str, str], ...] = ()

    def values(self, name: str) -> tuple[str, ...]:
        """Every value of *name*, the top-most first."""
        wanted = name.lower()
        return tuple(value for key, value in self.items if key == wanted)

    def first(self, name: str) -> str | None:
        """The top-most value of *name*, or None when the header is absent."""
        wanted = name.lower()
        return next((value for key, value in self.items if key == wanted), None)

    def has(self, name: str) -> bool:
        """Whether *name* is present at all (with any value, empty included)."""
        return self.first(name) is not None


@dataclass(frozen=True, slots=True, repr=False)
class ParsedMail:
    """A parsed message, as handlers see it. Header values are as the sender wrote them.

    ``from_address`` is set only when the message has exactly one ``From``
    header holding exactly one well-formed address (``from_addresses`` lists
    what the headers hold, up to :data:`RECIPIENTS_MAX`): a message "from" two
    people, or with a malformed ``From``, has no sender a handler could match.
    The envelope and ``auth`` come from the source and the operator's
    receiving server; the pipeline fills them in before the classifier and the
    handlers see the message.
    """

    message_id: str | None
    from_address: str | None
    from_name: str | None
    subject: str | None
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()
    #: Every address in the ``From`` headers (more than one: ``from_address`` is None).
    from_addresses: tuple[str, ...] = ()
    #: ``Delivered-To`` and ``X-Original-To`` addresses, added by the receiving server at delivery.
    delivered_to: tuple[str, ...] = ()
    #: The top-level ``Content-Type`` (``type/subtype``, lower-case); ``text/plain`` when absent or unreadable.
    content_type: str = "text/plain"
    #: The top-level headers, for the classifier, the authentication reader and handlers.
    headers: HeaderView = field(default_factory=HeaderView, compare=False, repr=False)
    #: The reverse path the source reported: ``""`` for the null sender, None when the source did not say.
    envelope_from: str | None = None
    #: The recipients the source reported.
    envelope_to: tuple[str, ...] = ()
    #: The trusted ``Authentication-Results`` (:mod:`.auth_results`); untrusted until the pipeline reads them.
    auth: AuthResults = field(default=UNTRUSTED, compare=False)
    #: The operator's recipient template, supplied by the pipeline for token detection.
    reply_address_template: str = field(default="", compare=False)
    #: The parsed message, for the body and attachment helpers. Read headers through the fields above.
    message: EmailMessage | None = field(default=None, compare=False, repr=False)


# ---------------------------------------------------------------------------
# Message-ID and the dedupe key
# ---------------------------------------------------------------------------


def normalize_message_id(value: str | None) -> str | None:
    """The ``Message-ID`` in a form two copies of one message share, or None when there is none.

    Control characters and folding white space are removed, the angle brackets
    are dropped (the first ``<...>`` wins when the value holds more), and the
    domain part is lower-cased (the local part is case-sensitive). ``<>``, blank
    values and values of control characters only count as none.
    """
    if not value:
        return None
    compact = _CONTROL.sub("", strip_surrogates("".join(str(value).split())))
    match = _ANGLE.search(compact)
    core = match.group(1) if match else compact.strip("<>")
    if not core:
        return None
    local, at, domain = core.rpartition("@")
    return f"{local}@{domain.lower()}" if at else core


def message_id_hash(message_id: str | None, raw: bytes) -> str:
    """The dedupe key: SHA-256 (hex) of the normalized ``Message-ID``, or of the raw bytes without one.

    The two inputs carry different prefixes, so a message without a
    ``Message-ID`` can never collide with one that has it.
    """
    normalized = normalize_message_id(message_id)
    if normalized is None:
        return hashlib.sha256(b"raw\x00" + raw).hexdigest()
    return hashlib.sha256(b"mid\x00" + normalized.encode("utf-8", "replace")).hexdigest()


def content_key(key: str, raw_sha256: str) -> str:
    """The dedupe key of a message whose ``Message-ID`` an earlier message with other bytes already holds.

    Derived from the first key and the bytes, so a redelivery of this very
    message meets its own row again, and it can never equal a plain key (other prefix).
    """
    return hashlib.sha256(b"mid+raw\x00" + key.encode("ascii") + b"\x00" + raw_sha256.encode("ascii")).hexdigest()


# ---------------------------------------------------------------------------
# Header helpers
# ---------------------------------------------------------------------------


def header_block(raw: bytes) -> bytes:
    """The header block of *raw* (up to the first blank line), at most :data:`HEADER_BLOCK_MAX` bytes."""
    window = raw[: HEADER_BLOCK_MAX + 4]
    match = _BLANK_LINE.search(window)
    end = match.start() if match else len(window)
    return window[: min(end, HEADER_BLOCK_MAX)]


def header_prefix(raw: bytes) -> bytes:
    """What to keep of an oversized message: its header block with the blank line that ends it.

    The blank line shows the block is complete, which a refusal notice needs
    (:func:`specivo.services.inbound_mail.notices.send_core_refusal`). A block
    that is cut off, or longer than :data:`HEADER_BLOCK_MAX`, is kept without one
    (a block of exactly that size keeps it, but gets no notice either).
    """
    window = raw[: HEADER_BLOCK_MAX + 4]
    match = _BLANK_LINE.search(window)
    if match is None or match.start() > HEADER_BLOCK_MAX:
        return header_block(raw)
    return window[: match.end()]


def clean_text(value: object, limit: int) -> str | None:
    """*value* as one line of text (control characters folded to a space), cut to *limit*; None when blank."""
    if value is None:
        return None
    text = _CONTROL.sub(" ", strip_surrogates(str(value))).strip()
    return text[:limit] or None


def _raw_values(message: Message, name: str) -> list[str]:
    """The raw (undecoded, unparsed) values of the first :data:`RECIPIENTS_MAX` *name* headers.

    A value longer than :data:`HEADER_VALUE_MAX` is skipped. Reading
    ``raw_items()`` keeps ``policy.default`` from parsing anything.
    """
    wanted = name.lower()
    found: list[str] = []
    for key, value in message.raw_items():
        if key.lower() != wanted:
            continue
        text = from_wire(str(value))
        if len(text) <= HEADER_VALUE_MAX:
            found.append(text)
        if len(found) >= RECIPIENTS_MAX:
            break
    return found


def _decoded(value: str) -> str:
    """*value* with its RFC 2047 encoded words decoded.

    The raw text stays when a word does not decode or names a charset that is
    not a mail charset (:func:`~specivo.services.inbound_mail.charsets.mail_codec`).
    """
    try:
        parts = decode_header(value)
        if any(charset and mail_codec(charset) is None for _part, charset in parts):
            return value
        return strip_surrogates(str(make_header(parts)))
    except Exception:  # noqa: BLE001 - a broken encoded word keeps its raw text
        return value


def _header(message: Message, name: str) -> str | None:
    values = _raw_values(message, name)
    return values[0] if values else None


def _first_addresses(value: str) -> str:
    """*value* cut before its :data:`RECIPIENTS_MAX`-th top-level comma, so at most that many get parsed."""
    count = 0
    quoted = escaped = False
    depth = 0
    for index, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted and char in "(<":
            depth += 1
        elif not quoted and char in ")>":
            depth = max(depth - 1, 0)
        elif char == "," and not quoted and depth == 0:
            count += 1
            if count >= RECIPIENTS_MAX:
                return value[:index]
    return value


def _parse_addresses(value: str) -> list[tuple[str, str]]:
    try:
        return getaddresses([_first_addresses(value)])
    except Exception:  # noqa: BLE001 - a malformed address header reads as absent
        return []


def _addresses(message: Message, name: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for value in _raw_values(message, name):
        found.extend(_parse_addresses(value))
        if len(found) >= RECIPIENTS_MAX:
            break
    return found[:RECIPIENTS_MAX]


def _first_from(message: Message) -> tuple[str | None, str | None]:
    """The first ``From`` address and its display name, cut to their columns."""
    for name, address in _addresses(message, "From"):
        if address:
            return clean_text(address, ADDRESS_MAX), clean_text(_decoded(name) if name else None, NAME_MAX)
    return None, None


def _header_fields(message: Message) -> MailHeaders:
    from_address, from_name = _first_from(message)
    message_id = normalize_message_id(_header(message, "Message-ID"))
    return MailHeaders(
        message_id=message_id[:MESSAGE_ID_MAX] if message_id else None,
        from_address=from_address,
        from_name=from_name,
        subject=clean_text(_decoded(subject) if (subject := _header(message, "Subject")) else None, SUBJECT_MAX),
    )


def _header_only(raw: bytes) -> Message:
    """The header block of *raw* as a message, with ``compat32`` header objects.

    Only :meth:`~email.message.Message.raw_items` is read from it, which is the
    same under every policy. ``compat32`` matters for what the parser does on
    its own: closing the message reads its ``Content-Type``, and under
    ``policy.default`` that lazy header parse is quadratic in the value's size
    (seconds for a folded value near :data:`HEADER_BLOCK_MAX`), at intake, before
    any token check. ``compat32`` reads the raw string in linear time.
    """
    return BytesHeaderParser(policy=email.policy.compat32).parsebytes(header_block(raw))


def read_headers(raw: bytes) -> MailHeaders:
    """The log fields of *raw*, from its header block only. Never raises."""
    try:
        message = _header_only(raw)
    except Exception:  # noqa: BLE001 - an unreadable header block still gets a row (and a hash of the bytes)
        return MailHeaders(None, None, None, None)
    return _header_fields(message)


def delivered_to(raw: bytes) -> tuple[str, ...]:
    """The ``Delivered-To`` and ``X-Original-To`` addresses of *raw*, from its header block. Never raises.

    The receiving server adds them at delivery: for mail read from a mailbox
    they are the closest there is to the envelope recipients.
    """
    try:
        message = _header_only(raw)
        found = _recipients(message, "Delivered-To") + _recipients(message, "X-Original-To")
    except Exception:  # noqa: BLE001 - an unreadable header block has no recipients to read
        return ()
    return tuple(dict.fromkeys(found))[:RECIPIENTS_MAX]


# ---------------------------------------------------------------------------
# The whole message
# ---------------------------------------------------------------------------


def _recipients(message: Message, name: str) -> tuple[str, ...]:
    found = [clean_text(address, ADDRESS_MAX) for _name, address in _addresses(message, name)]
    return tuple(a for a in found if a)


def _references(message: Message) -> tuple[str, ...]:
    value = _header(message, "References") or ""
    found: list[str] = []
    for match in _ANGLE.finditer(value):
        normalized = normalize_message_id(match.group(0))
        if normalized:
            found.append(normalized[:MESSAGE_ID_MAX])
            if len(found) >= RECIPIENTS_MAX:
                break
    return tuple(found)


def parse_mail(raw: bytes) -> ParsedMail:
    """Parse *raw* for the handlers. Raises :class:`UnparseableMailError` when it is not a message.

    The parser enforces its limits on every part while it runs
    (:mod:`.bounded_parser`: parts, nesting depth, header length and count,
    lines); the size cap of intake (``MAIL_IN_MAX_MESSAGE_MB``) comes before
    it. CPU-bound: the pipeline runs it in a thread and waits for it inside the
    Celery task, whose hard time limit ends the worker process should a parse
    still run away.
    """
    try:
        message = parse_bounded(raw)
    except MailLimitError as exc:
        raise UnparseableMailError(str(exc)) from exc
    except Exception as exc:
        raise UnparseableMailError(type(exc).__name__) from exc
    if not message.keys():
        raise UnparseableMailError("no headers")
    fields = _header_fields(message)
    in_reply_to = normalize_message_id(_header(message, "In-Reply-To"))
    from_address, from_name = _single_sender(message)
    return ParsedMail(
        message_id=fields.message_id,
        from_address=from_address,
        from_name=from_name,
        subject=fields.subject,
        to=_recipients(message, "To"),
        cc=_recipients(message, "Cc"),
        in_reply_to=in_reply_to[:MESSAGE_ID_MAX] if in_reply_to else None,
        references=_references(message),
        from_addresses=_recipients(message, "From"),
        delivered_to=(_recipients(message, "Delivered-To") + _recipients(message, "X-Original-To"))[:RECIPIENTS_MAX],
        content_type=_content_type(message),
        headers=_header_view(message),
        message=message,
    )


def _single_sender(message: Message) -> tuple[str | None, str | None]:
    """The sender: exactly one ``From`` header holding exactly one well-formed address; else none.

    Two ``From`` headers, a second entry (even an empty or malformed one) or an
    entry without ``local@domain`` all leave the message without a sender, so a
    handler never matches a user on an ambiguous ``From``.
    """
    values = [v for key, v in message.raw_items() if key.lower() == "from"]
    if len(values) != 1:
        return None, None
    text = from_wire(str(values[0]))
    entries = _parse_addresses(text) if len(text) <= HEADER_VALUE_MAX else []
    if len(entries) != 1:
        return None, None
    name, address = entries[0]
    local, at, domain = address.rpartition("@")
    if not (at and local and domain):
        return None, None
    return clean_text(address, ADDRESS_MAX), clean_text(_decoded(name) if name else None, NAME_MAX)


def _header_view(message: Message) -> HeaderView:
    items: list[tuple[str, str]] = []
    for key, value in message.raw_items():
        text = from_wire(str(value))
        if len(text) > HEADER_VALUE_MAX:
            continue
        # Folding white space becomes one space; anything else a reader could take for a word
        # break (a control, white space outside ASCII, a zero-width or bidi mark) becomes U+FFFD,
        # so the view never creates a token the receiving server did not see.
        items.append((str(key).strip().lower(), UNREADABLE.sub("\ufffd", ASCII_SPACE.sub(" ", text)).strip(" ")))
    return HeaderView(tuple(items))


_MIME_TYPE = re.compile(r"^([a-z0-9!#$&^_.+-]+)/([a-z0-9!#$&^_.+-]+)$")


def _content_type(message: Message) -> str:
    """The top-level ``type/subtype``, read from the raw header (no lazy header object)."""
    value = _header(message, "Content-Type")
    if value is None:
        return "text/plain"
    essence = _CONTROL.sub("", value).split(";", 1)[0].strip().lower()
    return essence if _MIME_TYPE.match(essence) else "text/plain"
