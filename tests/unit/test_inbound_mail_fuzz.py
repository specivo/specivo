"""Seeded fuzzing of the inbound mail reader, without a database.

Every input is a mutation of a known message (the fixture corpus in
``tests/fixtures/mail/`` plus two built here), made by ``random.Random`` with
a fixed string seed (``"<kind>:<n>"``), so a failure names a seed that
rebuilds the very same bytes: ``_mutated(kind, n)``.

Each input goes through what the pipeline does with a message before a
handler acts on it:

- ``read_headers`` and ``delivered_to`` (intake; documented never to raise);
- ``parse_mail`` (may raise only ``UnparseableMailError``);
- for a parsed message: ``classify``, ``read_auth_results``, ``extract_reply``,
  ``select_attachments`` and ``ReplyHandler.claim`` (none documents an
  exception for any message ``parse_mail`` returned, so none may raise);
- ``mail_reply_token.find_tokens`` and ``parse`` on the recipients and
  references of the input;
- for a sample, the trial parse in the child process
  (``parse_guard.parse_with_deadline``), which must agree with the parse in
  this process.

Every call is timed with ``time.monotonic``. The parser stops each input at
its own limits (``bounded_parser``) long before any of them grows large: the
slowest call of the seeded inputs takes about 0.1 s, so a call in this
process gets :data:`CALL_SECONDS`, twenty times that. The child gets the deadline the pipeline gives it
(``PARSE_SECONDS``) plus its start-up.

What the fuzzer found and the code does not handle yet is listed in
:data:`KNOWN_FAILURES` (exact seeds and stages, so nothing else is hidden),
each with a strict xfail reproducer: once the code is fixed, the reproducer
passes, fails as strict, and both entries go.
"""

from __future__ import annotations

import base64
import dataclasses
import random
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from specivo.core import mail_reply_token
from specivo.core.constants import MAX_FILES_PER_COMMENT
from specivo.services.inbound_mail import bounded_parser, parse_guard
from specivo.services.inbound_mail.attachments import select_attachments
from specivo.services.inbound_mail.auth_results import AuthResults, read_auth_results
from specivo.services.inbound_mail.classify import Classification, OwnMarks, classify, reply_shapes
from specivo.services.inbound_mail.handlers.reply import ReplyHandler
from specivo.services.inbound_mail.parsing import (
    MailHeaders,
    ParsedMail,
    UnparseableMailError,
    delivered_to,
    parse_mail,
    read_headers,
)
from specivo.services.inbound_mail.reply_text import ReplyText, extract_reply
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS
from specivo.testing.inbound_mail import build_message

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mail"
TEMPLATE = "specivo+{token}@example.com"
AUTHSERV_IDS = ("mx.example.com",)
KEYS = mail_reply_token.ReplyTokenKeys("example-secret-for-reply-token-fuzz")
NOW = datetime(2026, 8, 15, 15, tzinfo=UTC)
VALID_TOKEN = mail_reply_token.issue(42, 71, 0, 17, NOW, KEYS) or ""
OWN = OwnMarks(
    addresses=frozenset({"specivo@example.com", "tracker@example.com"}),
    reply_shapes=reply_shapes(TEMPLATE),
    instance_id="fuzz-instance",
    message_id_domain="example.com",
)
HANDLER = ReplyHandler()

#: Seconds one call in this process may take (it takes milliseconds; the margin is for a loaded machine).
CALL_SECONDS = 2.0
#: Seconds the trial parse in the child may take: the pipeline's own deadline plus the interpreter's start.
CHILD_SECONDS = parse_guard.PARSE_SECONDS + 5.0
#: Seeds per mutation kind (the "mixed" kind, which stacks several, gets more).
SEEDS = 50
MIXED_SEEDS = 150

_HEAD_END = re.compile(rb"\r?\n\r?\n")
_CONTROLS = re.compile("[\x00-\x1f\x7f]")
_BAD_CHARSETS = (
    "",
    "x-unknown",
    "utf-7",
    "utf-16",
    "utf-32-be",
    "rot13",
    "base64",
    "zlib",
    "uu",
    "hex",
    "idna",
    "punycode",
    "unicode-escape",
    "raw-unicode-escape",
    "cp1252",
    "iso-2022-jp",
    "gb18030",
    "\x00",
    "utf-8\r\nBcc: x@example.com",
    "a" * 300,
    '"utf-8',
    "utf-8'en'",
    "..",
)
_WEIRD = (
    b"\x00",
    b"\r",
    b"\n",
    b"\r\n",
    b"\r\n\r\n",
    b"\n\t",
    b"\r\nBcc: injected@example.com\r\n",
    b"\xff\xfe",
    b"\xe2\x80\xae",
    b"\x1b[31m",
    b"=?",
    b"?=",
    b"--",
    b";",
    b'"',
    b"(",
    b"<",
)


# ---------------------------------------------------------------------------
# The corpus and its helpers
# ---------------------------------------------------------------------------


def _with_attachment() -> bytes:
    message = EmailMessage()
    message["From"] = "Alex Doe <alex@example.com>"
    message["To"] = f"specivo+{VALID_TOKEN}@example.com"
    message["Subject"] = "Re: [ACME-1] Login page"
    message["Message-ID"] = "<attached-1@mail.example.com>"
    message["References"] = f"<specivo-reply.{VALID_TOKEN}@example.com>"
    message.set_content("See the attached log.\n\nOn Tue, Alex wrote:\n> quoted\n")
    message.add_alternative("<p>See the attached log.</p><blockquote>quoted</blockquote>", subtype="html")
    message.add_attachment(b"line one\nline two\n", maintype="text", subtype="plain", filename="log.txt")
    message.add_attachment(b"\x89PNG\r\n\x1a\n" + bytes(64), maintype="image", subtype="png", filename="shot.png")
    return message.as_bytes()


def _corpus() -> tuple[bytes, ...]:
    files = tuple(path.read_bytes() for path in sorted(FIXTURES.glob("*.eml")))
    return (*files, build_message(), _with_attachment())


CORPUS = _corpus()


def _split(raw: bytes) -> tuple[bytes, bytes, bytes]:
    """*raw* as (header block, separator, body); a message without a blank line is all header."""
    match = _HEAD_END.search(raw)
    if match is None:
        return raw, b"\r\n\r\n", b""
    return raw[: match.start()], raw[match.start() : match.end()], raw[match.end() :]


def _header_lines(head: bytes) -> list[bytes]:
    return [line for line in re.split(rb"\r?\n", head) if line]


def _join(lines: list[bytes], body: bytes) -> bytes:
    return b"\r\n".join(lines) + b"\r\n\r\n" + body


def _random_bytes(rng: random.Random, size: int) -> bytes:
    return bytes(rng.randrange(256) for _ in range(size))


def _random_ascii(rng: random.Random, size: int, alphabet: str) -> str:
    return "".join(rng.choice(alphabet) for _ in range(size))


def _replace_header(raw: bytes, name: bytes, value: bytes) -> bytes:
    """*raw* with every *name* header dropped and one ``name: value`` put on top."""
    head, _sep, body = _split(raw)
    lines = [line for line in _header_lines(head) if not line.lower().startswith(name.lower() + b":")]
    return _join([name + b": " + value, *lines], body)


# ---------------------------------------------------------------------------
# Mutations: each takes the generator and a message, and returns new bytes
# ---------------------------------------------------------------------------


def _byte_flip(rng: random.Random, raw: bytes) -> bytes:
    data = bytearray(raw)
    for _ in range(rng.randint(1, 40)):
        index = rng.randrange(len(data))
        data[index] = data[index] ^ (1 << rng.randrange(8)) if rng.random() < 0.5 else rng.randrange(256)
    return bytes(data)


def _truncate(rng: random.Random, raw: bytes) -> bytes:
    head, _sep, _body = _split(raw)
    end = rng.randrange(len(head) + 1) if rng.random() < 0.5 else rng.randrange(len(raw) + 1)
    return raw[:end]


def _duplicate_header(rng: random.Random, raw: bytes) -> bytes:
    head, _sep, body = _split(raw)
    lines = _header_lines(head) or [b"Subject: x"]
    line = rng.choice([candidate for candidate in lines if candidate[:1] not in b" \t"] or lines)
    count = rng.choice((2, 3, 50, bounded_parser.HEADERS_MAX - 1, bounded_parser.HEADERS_MAX + 1, 3000))
    at = rng.randrange(len(lines) + 1)
    return _join([*lines[:at], *([line] * count), *lines[at:]], body)


def _huge_header(rng: random.Random, raw: bytes) -> bytes:
    name = rng.choice(
        (b"Subject", b"X-Fuzz", b"From", b"To", b"References", b"Content-Type", b"Authentication-Results")
    )
    size = rng.choice(
        (bounded_parser.HEADER_VALUE_MAX - 64, bounded_parser.HEADER_VALUE_MAX + 1, 64 * 1024, 300 * 1024)
    )
    unit = rng.choice((b"a", b"<x@example.com> ", b"=?utf-8?q?a?=", b",", b"(", b'"', b"\\", b"a@b, ", b"; x=y"))
    value = (unit * (size // len(unit) + 1))[:size]
    if rng.random() < 0.5:
        value = b"\r\n ".join(value[i : i + 70] for i in range(0, len(value), 70))
    head, _sep, body = _split(raw)
    lines = _header_lines(head)
    lines.insert(rng.randrange(len(lines) + 1), name + b": " + value)
    return _join(lines, body)


def _boundary(rng: random.Random) -> str:
    shape = rng.randrange(5)
    if shape == 0:
        return ""
    if shape == 1:
        return _random_ascii(rng, rng.randint(71, 300), "abc-'()+_,./:=? ")
    if shape == 2:
        return "--"
    return _random_ascii(rng, rng.randint(1, 30), "abcXYZ0129-'()+_,./:=? \"")


def _random_boundaries(rng: random.Random, raw: bytes) -> bytes:
    boundary = _boundary(rng)
    marker = boundary.encode("utf-8")
    _head, _sep, body = _split(raw)
    pieces = [
        b"From: a@example.com",
        f"Content-Type: multipart/{rng.choice(('mixed', 'alternative', 'related'))}".encode(),
    ]
    pieces[-1] += b'; boundary="' + marker + b'"' if rng.random() < 0.7 else b"; boundary=" + marker
    out = [b"--" + marker + b"\r\nContent-Type: text/plain\r\n\r\n" + body[:2000]]
    for _ in range(rng.randint(0, 120)):
        kind = rng.choice((b"text/plain", b"text/html", b"application/octet-stream", b"multipart/mixed"))
        out.append(b"--" + marker + b"\r\nContent-Type: " + kind + b"\r\n\r\n" + _random_bytes(rng, rng.randint(0, 40)))
        if rng.random() < 0.1:
            out.append(b"--" + marker[: rng.randrange(len(marker) + 1)])
    if rng.random() < 0.6:
        out.append(b"--" + marker + b"--")
    return _join(pieces, b"\r\n".join(out) + b"\r\n")


def _deep_nesting(rng: random.Random, raw: bytes) -> bytes:
    _head, _sep, body = _split(raw)
    inner = b"Content-Type: text/plain\r\n\r\n" + body[:500]
    for level in range(rng.randint(2, 40)):
        if rng.random() < 0.5:
            marker = f"b{level}".encode()
            inner = (
                b"Content-Type: multipart/mixed; boundary=" + marker + b"\r\n\r\n--" + marker + b"\r\n" + inner
            ) + (b"\r\n--" + marker + b"--\r\n" if rng.random() < 0.8 else b"")
        else:
            inner = b"Content-Type: message/rfc822\r\n\r\nFrom: b@example.com\r\n" + inner
    return b"From: a@example.com\r\nTo: tracker@example.com\r\n" + inner


def _wrong_charset(rng: random.Random, raw: bytes) -> bytes:
    charset = rng.choice(_BAD_CHARSETS).encode("utf-8")
    subtype = rng.choice((b"plain", b"html"))
    body = _random_bytes(rng, rng.randint(0, 300)) if rng.random() < 0.5 else _split(raw)[2]
    with_type = _replace_header(raw, b"Content-Type", b"text/" + subtype + b"; charset=" + charset)
    head, _sep, _old = _split(with_type)
    lines = _header_lines(head)
    if rng.random() < 0.3:
        lines.append(b"Content-Disposition: attachment; filename*=" + charset + b"''%ff%fe%00.txt")
    return _join(lines, body)


def _nul_crlf(rng: random.Random, raw: bytes) -> bytes:
    data = raw
    for _ in range(rng.randint(1, 20)):
        head_len = len(_split(data)[0])
        limit = head_len if rng.random() < 0.6 else len(data)
        at = rng.randrange(limit + 1)
        data = data[:at] + rng.choice(_WEIRD) + data[at:]
    return data


def _garbage_payload(rng: random.Random) -> bytes:
    shape = rng.randrange(4)
    if shape == 0:
        return _random_bytes(rng, rng.randint(0, 2000))
    if shape == 1:
        return _random_ascii(rng, rng.randint(0, 4000), "ABCxyz019+/=\r\n !").encode()
    if shape == 2:
        return _random_ascii(rng, rng.randint(0, 4000), "=ZZ0F\r\n a").encode()
    return base64.b64encode(_random_bytes(rng, rng.randint(0, 3000)))[: -rng.randint(0, 3) or None]


def _transfer_garbage(rng: random.Random, raw: bytes) -> bytes:
    encoding = rng.choice(
        (b"base64", b"quoted-printable", b"x-uuencode", b"8bit", b"binary", b"BASE64 ", b"base64\x00")
    )
    marker = b"fuzzmark"
    parts = [b"--" + marker + b"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n" + _split(raw)[2][:2000]]
    for index in range(rng.randint(1, 25)):
        kind = rng.choice((b"text/plain", b"text/html", b"application/pdf", b"image/png", b"application/x-msdownload"))
        disposition = rng.choice((b"attachment", b"inline", b"form-data"))
        parts.append(
            b"--" + marker + b"\r\nContent-Type: " + kind + b"\r\nContent-Transfer-Encoding: " + encoding
            + b"\r\nContent-Disposition: " + disposition + b'; filename="f' + str(index).encode() + b'.bin"\r\n\r\n'
            + _garbage_payload(rng)
        )  # fmt: skip
    body = b"\r\n".join(parts) + b"\r\n--" + marker + b"--\r\n"
    return (
        _replace_header(raw, b"Content-Type", b"multipart/mixed; boundary=" + marker).split(b"\r\n\r\n", 1)[0]
        + b"\r\n\r\n"
        + body
    )


def _encoded_word(rng: random.Random) -> str:
    charset = rng.choice(_BAD_CHARSETS + ("utf-8", "iso-8859-1", "UTF-8*en"))
    encoding = rng.choice("BQbqX")
    payload = _random_ascii(rng, rng.randint(0, 60), "ABCabc=?_+/0189 \t%")
    return f"=?{charset}?{encoding}?{payload}?="


def _encoded_words(rng: random.Random, raw: bytes) -> bytes:
    words = " ".join(_encoded_word(rng) for _ in range(rng.randint(1, 30)))
    name = rng.choice((b"Subject", b"From", b"To", b"Cc", b"Reply-To"))
    value = words if name == b"Subject" else f"{words} <alex@example.com>"
    mutated = _replace_header(raw, name, value.encode("utf-8", "surrogateescape"))
    if rng.random() < 0.3:
        head, _sep, body = _split(mutated)
        lines = [*_header_lines(head), f'Content-Disposition: attachment; filename="{words}"'.encode()]
        mutated = _join(lines, body)
    return mutated


def _random_token(rng: random.Random) -> str:
    shape = rng.randrange(6)
    if shape == 0:
        return VALID_TOKEN
    if shape == 1:
        return VALID_TOKEN.upper()
    if shape == 2:
        position = rng.randrange(len(VALID_TOKEN))
        return VALID_TOKEN[:position] + rng.choice("a27z") + VALID_TOKEN[position + 1 :]
    if shape == 3:
        return _random_ascii(rng, 45, "abcdefghijklmnopqrstuvwxyz234567")
    if shape == 4:
        return "ab" + VALID_TOKEN[2:] if rng.random() < 0.5 else VALID_TOKEN + "a"
    return _random_ascii(rng, rng.randint(0, 120), "abcxyz2367<>@.,()+ \t")


def _random_reference(rng: random.Random) -> str:
    domain = rng.choice(("example.com", "EXAMPLE.COM", "-bad-", "a" * 300, "", "example.com.", "xn--e1a.example.com"))
    shape = rng.choice(("<specivo-reply.{t}@{d}>", "specivo-reply.{t}@{d}", "<specivo-reply.{t}@{d}", "<{t}@{d}>"))
    return shape.format(t=_random_token(rng), d=domain)


def _tokens(rng: random.Random, raw: bytes) -> bytes:
    addresses = ", ".join(f"specivo+{_random_token(rng)}@example.com" for _ in range(rng.randint(1, 60)))
    references = rng.choice((" ", ",", "", "\r\n ", "(c)")).join(
        _random_reference(rng) for _ in range(rng.randint(1, 60))
    )
    mutated = _replace_header(raw, b"To", addresses.encode())
    mutated = _replace_header(mutated, b"References", references.encode())
    if rng.random() < 0.5:
        mutated = _replace_header(mutated, b"In-Reply-To", _random_reference(rng).encode())
    if rng.random() < 0.3:
        mutated = _replace_header(mutated, b"Cc", addresses[::-1].encode())
    return mutated


def _auth_results(rng: random.Random, raw: bytes) -> bytes:
    head, _sep, body = _split(raw)
    lines = _header_lines(head)
    for _ in range(rng.randint(1, 8)):
        authserv = rng.choice(("mx.example.com", "MX.EXAMPLE.COM", "other.example.com", '"mx.example.com"', "(x)", ""))
        methods = "; ".join(
            f"{rng.choice(('dkim', 'spf', 'dmarc', 'arc', 'x'))}="
            f"{rng.choice(('pass', 'fail', 'none', 'p"ass', '', '(c)pass'))} "
            f"{rng.choice(('header.d', 'header.from', 'smtp.mailfrom', 'header.i'))}="
            f"{rng.choice(('example.com', 'EXAMPLE.com', 'xn--', 'Kexample.com', '"a;b"', '((((((', 'a' * 300))}"
            for _ in range(rng.randint(0, 30))
        )
        lines.insert(0, f"Authentication-Results: {authserv}; {methods}".encode())
    return _join(lines, body)


Mutation = Callable[[random.Random, bytes], bytes]
MUTATIONS: dict[str, Mutation] = {
    "byte_flip": _byte_flip,
    "truncate": _truncate,
    "duplicate_header": _duplicate_header,
    "huge_header": _huge_header,
    "boundaries": _random_boundaries,
    "deep_nesting": _deep_nesting,
    "wrong_charset": _wrong_charset,
    "nul_crlf": _nul_crlf,
    "transfer_garbage": _transfer_garbage,
    "encoded_words": _encoded_words,
    "tokens": _tokens,
    "auth_results": _auth_results,
}


@dataclasses.dataclass(frozen=True)
class FuzzCase:
    """One reproducible input: the seed, the bytes, and the envelope the source reported with them."""

    seed: str
    raw: bytes
    envelope_from: str | None
    envelope_to: tuple[str, ...]


def _envelope(rng: random.Random) -> tuple[str | None, tuple[str, ...]]:
    sender = rng.choice((None, "", "alex@example.com", "MAILER-DAEMON@example.com", "<>", "\x00"))
    recipients = rng.choice(
        (
            (),
            (f"specivo+{VALID_TOKEN}@example.com",),
            (f"specivo+{_random_token(rng)}@example.com",),
            ("tracker@example.com", "\r\n", ""),
        )
    )
    return sender, recipients


def _mutated(kind: str, n: int) -> FuzzCase:
    """The *n*-th input of *kind*; the same arguments always give the same case."""
    seed = f"{kind}:{n}"
    rng = random.Random(seed)
    raw = rng.choice(CORPUS)
    if kind == "mixed":
        for name in rng.sample(sorted(MUTATIONS), rng.randint(2, 4)):
            raw = MUTATIONS[name](rng, raw)
    else:
        raw = MUTATIONS[kind](rng, raw)
    sender, recipients = _envelope(rng)
    return FuzzCase(seed, raw, sender, recipients)


# ---------------------------------------------------------------------------
# Running one case through the reader
# ---------------------------------------------------------------------------


class _Run:
    """Calls each function of a case, collecting failures (an unexpected exception, a slow call, a broken result)."""

    def __init__(self, case: FuzzCase) -> None:
        self.case = case
        self.failures: list[tuple[str, str, str]] = []

    def call(
        self,
        stage: str,
        fn: Callable[..., Any],
        *args: Any,
        expected: tuple[type[BaseException], ...] = (),
        **kwargs: Any,
    ) -> Any:
        start = time.monotonic()
        result = None
        try:
            result = fn(*args, **kwargs)
        except expected:
            result = None
        except Exception as exc:  # every unexpected exception is a finding
            self.fail(stage, f"{type(exc).__name__}: {str(exc)[:200]}")
        elapsed = time.monotonic() - start
        if elapsed > CALL_SECONDS:
            self.fail(stage, f"took {elapsed:.2f}s (bound {CALL_SECONDS}s)")
        return result

    def fail(self, stage: str, detail: str) -> None:
        self.failures.append((self.case.seed, stage, detail))

    def check(self, stage: str, condition: bool, what: str) -> None:
        if not condition:
            self.fail(stage, what)


def _check_headers(run: _Run, headers: MailHeaders | None) -> None:
    run.check("read_headers", isinstance(headers, MailHeaders), "returned no MailHeaders")
    if isinstance(headers, MailHeaders):
        for value in (headers.from_address, headers.from_name, headers.subject):
            run.check("read_headers", value is None or not _CONTROLS.search(value), "kept a control character")


def _check_parsed(run: _Run, mail: ParsedMail) -> None:
    run.check(
        "parse_mail",
        all("\r" not in v and "\n" not in v and "\x00" not in v for _k, v in mail.headers.items),
        "a header view value holds CR, LF or NUL",
    )
    run.check("classify", isinstance(run.call("classify", classify, mail, OWN), Classification), "gave no class")
    auth = run.call("read_auth_results", read_auth_results, mail, AUTHSERV_IDS)
    run.check("read_auth_results", isinstance(auth, AuthResults), "gave no AuthResults")
    message = mail.message
    run.check("parse_mail", message is not None, "returned no message")
    if message is None:
        return
    reply = run.call("extract_reply", extract_reply, message, issue_key="ACME-1", issue_subject="Login page")
    run.check(
        "extract_reply", isinstance(reply, ReplyText) and len(reply.text) <= MAX_MARKDOWN_CHARS, "gave no bounded text"
    )
    limit = random.Random(run.case.seed).choice((16, 1024, 10 * 1024 * 1024))
    selected = run.call("select_attachments", select_attachments, message, max_file_size=limit)
    run.check(
        "select_attachments",
        isinstance(selected, tuple) and len(selected[0]) <= MAX_FILES_PER_COMMENT,
        "gave no selection within the file cap",
    )
    claim = run.call("claim", HANDLER.claim, mail, None)
    if run.case.envelope_to[:1] == (f"specivo+{VALID_TOKEN}@example.com",):
        run.check("claim", claim is not None and claim.data == {"token": VALID_TOKEN}, "missed the envelope token")


def _check_tokens(run: _Run, mail: ParsedMail | None) -> None:
    text = run.case.raw.decode("utf-8", "replace")
    addresses = (*run.case.envelope_to, *(mail.to + mail.cc if mail else ()), *text.split())
    found = run.call("find_tokens", mail_reply_token.find_tokens, addresses, text, TEMPLATE)
    run.check("find_tokens", isinstance(found, list), "gave no list")
    for token, _source in found or ():
        payload = run.call("parse", mail_reply_token.parse, token)
        run.check("find_tokens", payload is not None and token == token.lower(), "gave a token parse refuses")


def _run_case(case: FuzzCase) -> list[tuple[str, str, str]]:
    run = _Run(case)
    _check_headers(run, run.call("read_headers", read_headers, case.raw))
    run.check("delivered_to", isinstance(run.call("delivered_to", delivered_to, case.raw), tuple), "gave no tuple")
    parsed = run.call("parse_mail", parse_mail, case.raw, expected=(UnparseableMailError,))
    mail = None
    if parsed is not None:
        mail = dataclasses.replace(
            parsed, envelope_from=case.envelope_from, envelope_to=case.envelope_to, reply_address_template=TEMPLATE
        )
        _check_parsed(run, mail)
    _check_tokens(run, mail)
    return run.failures


# ---------------------------------------------------------------------------
# Known findings: give each entry a strict xfail reproducer here. Fix the code, then drop both.
# ---------------------------------------------------------------------------

#: (seed, stage) pairs the code does not handle yet. None are open.
KNOWN_FAILURES: frozenset[tuple[str, str]] = frozenset()


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


#: Regressions for seeds wrong_charset:18, wrong_charset:49 and mixed:221: ``parse_mail`` accepts these,
#: and every read of their ``Content-Disposition`` used to raise in the part walkers.
RFC2231_REPRODUCERS = {
    "utf-16 odd length": b"Content-Disposition: attachment; filename*=utf-16''%00",
    "utf-32 truncated": b"Content-Disposition: attachment; filename*=utf-32-be''%ff%fe%00",
    "not a text codec": b"Content-Disposition: attachment; filename*=idna''%ff",
    "NUL in the charset": b"Content-Disposition: attachment; filename*=\x00''x",
    "inline, not a text codec": b"Content-Disposition: inline; filename*=idna''%ff",
}


def _rfc2231_message(header: bytes) -> EmailMessage:
    parsed = parse_mail(b"From: alex@example.com\r\nTo: tracker@example.com\r\n" + header + b"\r\n\r\nHello.\r\n")
    assert parsed.message is not None
    return parsed.message


@pytest.mark.parametrize("header", RFC2231_REPRODUCERS.values(), ids=RFC2231_REPRODUCERS.keys())
def test_a_hostile_rfc2231_charset_reads_as_a_file_with_the_fallback_name(header: bytes) -> None:
    """The part stays a file (never the reply body), named as a file whose name cannot be read."""
    mail = _rfc2231_message(header)
    assert extract_reply(mail).text == ""
    kept, skipped = select_attachments(mail, max_file_size=1024)
    assert [(file.filename, file.content_type) for file in kept] == [("attachment", "text/plain")]
    assert skipped == []


def test_a_hostile_rfc2231_part_beside_a_readable_body_is_the_only_file() -> None:
    raw = (
        b"From: alex@example.com\r\nTo: tracker@example.com\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b1"\r\n\r\n'
        b"--b1\r\nContent-Type: text/plain\r\n\r\nThe checklist is done.\r\n"
        b"--b1\r\nContent-Type: text/plain\r\nContent-Disposition: inline; filename*=idna''%ff\r\n\r\nNotes.\r\n"
        b"--b1--\r\n"
    )
    parsed = parse_mail(raw)
    assert parsed.message is not None
    assert extract_reply(parsed.message).text == "The checklist is done."
    kept, skipped = select_attachments(parsed.message, max_file_size=1024)
    assert [(file.filename, file.content_type) for file in kept] == [("attachment", "text/plain")]
    assert skipped == []


@pytest.mark.parametrize("name", [None, "notes.txt"])
def test_a_hostile_parameter_other_than_filename_keeps_the_body_a_body(name: str | None) -> None:
    """Only an unreadable ``filename`` makes the part a file; the name falls back to ``Content-Type`` as usual."""
    content_type = b"Content-Type: text/plain" + (f'; name="{name}"'.encode() if name else b"")
    mail = _rfc2231_message(content_type + b"\r\nContent-Disposition: inline; foo*=idna''%ff")
    kept, _skipped = select_attachments(mail, max_file_size=1024)
    if name is None:
        assert extract_reply(mail).text == "Hello."
        assert kept == []
    else:
        assert extract_reply(mail).text == ""
        assert [file.filename for file in kept] == [name]


def _folded_content_type(size: int) -> bytes:
    value = (b"<x@example.com> " * (size // 16 + 1))[:size]
    folded = b"\r\n ".join(value[i : i + 70] for i in range(0, len(value), 70))
    return b"From: alex@example.com\r\nContent-Type: " + folded + b"\r\n\r\nHello.\r\n"


def _best_of_two(fn: Callable[[bytes], object], raw: bytes) -> float:
    times = []
    for _ in range(2):
        start = time.monotonic()
        fn(raw)
        times.append(time.monotonic() - start)
    return min(times)


@pytest.mark.parametrize("reader", [read_headers, delivered_to], ids=["read_headers", "delivered_to"])
def test_intake_header_time_grows_linearly_with_a_folded_content_type(reader: Callable[[bytes], object]) -> None:
    """Regression for seeds huge_header:2 and mixed:147: four times the header costs about four times the time.

    A ratio, not a wall-clock bound, so the result does not depend on the machine.
    Under ``policy.default`` 32 KB took ~0.09 s and 128 KB ~1.4 s (a ratio of ~15;
    256 KB, intake's whole header block, ~5 s). The floor keeps a loaded worker
    from failing on a few milliseconds.
    """
    small = _best_of_two(reader, _folded_content_type(64 * 1024))
    large = _best_of_two(reader, _folded_content_type(256 * 1024))
    assert large < 8 * max(small, 0.005), f"64 KB: {small:.3f}s, 256 KB: {large:.3f}s"


@pytest.mark.parametrize("kind", [*sorted(MUTATIONS), "mixed"])
def test_mutated_mail_is_read_or_refused_cleanly_and_in_time(kind: str) -> None:
    count = MIXED_SEEDS if kind == "mixed" else SEEDS
    failures = [
        f"{seed} {stage}: {detail}"
        for n in range(count)
        for seed, stage, detail in _run_case(_mutated(kind, n))
        if (seed, stage) not in KNOWN_FAILURES
    ]
    assert not failures, "\n".join(failures[:20])


def test_the_mutations_reach_both_outcomes_and_the_limits() -> None:
    """The fuzzer is not vacuous: it makes messages that parse, that are refused, and that hit each limit."""
    verdicts: set[str] = set()
    for kind in sorted(MUTATIONS):
        for n in range(SEEDS):
            try:
                parse_mail(_mutated(kind, n).raw)
                verdicts.add("parsed")
            except UnparseableMailError as exc:
                verdicts.add(str(exc))
    expected = {"parsed", "too many parts", "nested too deep", "header too long", "too many headers"}
    assert expected <= verdicts, sorted(verdicts)


#: Cases whose trial parse runs in the child process (each starts an interpreter, so only a sample).
CHILD_CASES = [(kind, n) for kind in sorted(MUTATIONS) for n in (0, 1)] + [("mixed", n) for n in range(6)]


@pytest.mark.parametrize(("kind", "n"), CHILD_CASES)
async def test_the_trial_parse_in_the_child_agrees_and_ends_in_time(kind: str, n: int) -> None:
    case = _mutated(kind, n)
    try:
        parse_mail(case.raw)
        here = "parsed"
    except UnparseableMailError:
        here = "refused"
    start = time.monotonic()
    try:
        await parse_guard.parse_with_deadline(case.raw)
        there = "parsed"
    except UnparseableMailError:
        there = "refused"
    elapsed = time.monotonic() - start
    assert elapsed < CHILD_SECONDS, f"{case.seed}: the child took {elapsed:.2f}s"
    assert there == here, f"{case.seed}: the child {there}, this process {here}"
