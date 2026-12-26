"""``Authentication-Results`` (RFC 8601): what the operator's own receiving server found.

Every header of a mail is written by whoever sent it, this one included. A
header is believed only when its ``authserv-id`` is one of the ids the
operator configured (``mail_in.authserv_ids``), and of those only the
**top-most** one: the last added, by the operator's own server, which removes
forged copies that carry its id (RFC 8601, section 5). Every other
``Authentication-Results`` header is ignored, whatever it says. With no ids
configured nothing is trusted and nothing is inferred.

:func:`read_auth_results` returns an :class:`AuthResults`: the DMARC result,
the DKIM results with their signing domains, the SPF result with its
``MAIL FROM`` domain, and ``aligned_pass``, true only when

- ``dmarc=pass`` and the server's ``header.from`` is the ``From`` domain;
- or a ``dkim=pass`` whose ``header.d`` is the ``From`` domain or a parent
  domain of it (at least two labels, so never a bare top-level domain);
- or an ``spf=pass`` whose ``smtp.mailfrom`` domain is the ``From`` domain;

and never when DMARC failed or the message has no single ``From`` address.
The core only records this; what a failure means is the handler's decision.

Pure: no database, no network, no DNS. The header is sender-controlled text,
so the reader is linear, bounded (the header is at most ``HEADER_VALUE_MAX``
long, values are cut to :data:`VALUE_MAX`), ASCII-only where it compares
(``str.lower`` would fold lookalikes such as U+212A into ASCII), quote-aware
(a quoted string never splits into words or hides a domain) and never raises
on malformed input. What it cannot read counts as absent; a trusted header it
cannot read means nothing is trusted, and :attr:`AuthResults.unreadable` says
so, because the operator's server did write a verdict there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from specivo.services.inbound_mail.charsets import ASCII_SPACE, UNREADABLE

try:  # IDNA 2008 with UTS #46 (installed with httpx); without it a Unicode domain is none.
    import idna as _idna
except ImportError:  # pragma: no cover - the package ships with the web stack
    _idna = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from specivo.services.inbound_mail.parsing import ParsedMail

#: DKIM results kept at most (DMARC and SPF are read from every result).
RESULTS_MAX = 50
#: Properties read per result at most.
PROPERTIES_MAX = 20
#: The longest authserv-id read.
VALUE_MAX = 255
#: The longest domain and label (RFC 1035).
DOMAIN_MAX = 253
LABEL_MAX = 63
#: Result values RFC 8601 and its method registries define; anything else reads as absent.
RESULT_VALUES = frozenset(
    {"pass", "fail", "softfail", "neutral", "none", "temperror", "permerror", "policy", "hardfail"}
)
#: Comment nesting read at most; a deeper comment makes the header unreadable.
_COMMENT_DEPTH_MAX = 8

# An escaped character, a quote, a parenthesis, or a run of anything else.
_PIECE = re.compile(r'\\.|["()]|[^\\"()]+', re.DOTALL)
# Leading comments before the authserv-id (not nested).
_LEADING_COMMENTS = re.compile(r"^\s*(?:\([^()]*\)\s*)*")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")
_METHOD = re.compile(r"^([a-z0-9][a-z0-9_\-]*)(?:/\d+)?$")
_DOMAIN = re.compile(r"^[a-z0-9_](?:[a-z0-9_\-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_\-]*[a-z0-9_])?)*$")


@dataclass(frozen=True, slots=True)
class AuthResults:
    """The parsed, trusted authentication results of one message."""

    #: Whether a header from a configured ``authserv-id`` was found and read.
    trusted: bool = False
    #: The ``authserv-id`` of the header that was read.
    authserv_id: str | None = None
    #: The DMARC result (``fail`` when any DMARC result in the header is a fail).
    dmarc: str | None = None
    #: ``(result, header.d)`` per DKIM result, in header order.
    dkim: tuple[tuple[str, str | None], ...] = ()
    #: ``(result, smtp.mailfrom domain)`` of the first SPF result.
    spf: tuple[str, str | None] | None = None
    #: An aligned pass for the ``From`` domain (see the module docstring).
    aligned_pass: bool = False
    #: The ``header.from`` domain the server named for DMARC.
    dmarc_from: str | None = field(default=None, repr=False)
    #: A header with a configured ``authserv-id`` was there but could not be read
    #: (or a header above it had an id that could not be read). Nothing is trusted.
    unreadable: bool = False

    def to_json(self) -> dict[str, Any]:
        """The value stored in ``inbound_messages.auth_results``."""
        return {
            "trusted": self.trusted,
            "authserv_id": self.authserv_id,
            "dmarc": self.dmarc,
            "dkim": [[result, domain] for result, domain in self.dkim],
            "spf": list(self.spf) if self.spf else None,
            "aligned_pass": self.aligned_pass,
            "unreadable": self.unreadable,
        }


#: Nothing trusted: no configured id, or no header from one.
UNTRUSTED = AuthResults()
#: Nothing trusted, although a header from a configured id is there: it could not be read.
UNREADABLE_RESULTS = AuthResults(unreadable=True)


@dataclass(frozen=True, slots=True)
class _Result:
    method: str
    result: str
    properties: dict[str, str]


# ---------------------------------------------------------------------------
# Reading the header
# ---------------------------------------------------------------------------


def _comment_depth(piece: str, depth: int) -> int | None:
    """The comment depth after *piece* inside a comment; None past :data:`_COMMENT_DEPTH_MAX`."""
    if piece == "(":
        return depth + 1 if depth < _COMMENT_DEPTH_MAX else None
    return depth - 1 if piece == ")" else depth


def _strip_comments(value: str) -> str | None:
    """*value* with its ``(comments)`` removed (quoted strings kept); None when they do not close or nest too deep."""
    out: list[str] = []
    depth = 0
    quoted = False
    for piece in _PIECE.findall(value):
        if depth:
            next_depth = _comment_depth(piece, depth)
            if next_depth is None:
                return None
            depth = next_depth
            if not depth:
                out.append(" ")
            continue
        if piece == '"':
            quoted = not quoted
        elif piece == "(" and not quoted:
            depth = 1
            continue
        out.append(piece)
    return None if depth or quoted else "".join(out)


def _split_outside_quotes(value: str, separator: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quoted = escaped = False
    for char in value:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return re.sub(r"\\(.)", r"\1", value[1:-1])
    return value


def _ascii_lower(value: str) -> str | None:
    """*value* lower-cased, or None when it is not ASCII (``str.lower`` folds lookalikes such as U+212A to ASCII)."""
    return value.lower() if value.isascii() else None


def _ascii_words(value: str) -> list[str]:
    """*value* split on ASCII white space only (``str.split`` also splits on U+00A0, U+3000, ...)."""
    return [w for w in ASCII_SPACE.split(value) if w]


def _id_token(word: str) -> str | None:
    token = _ascii_lower(_unquote(word).strip())
    return token if token and _TOKEN.match(token) and len(token) <= VALUE_MAX else None


def _authserv_id(first: str) -> str | None:
    """The ``authserv-id`` of the header's first segment (an optional version may follow it)."""
    words = _ascii_words(first)
    if not words or len(words) > 2:
        return None
    return _id_token(words[0])


def candidate_authserv_id(value: str) -> str | None:
    """The ``authserv-id`` a header names, read leniently (before comments and quotes are checked).

    This decides which header is *the* trusted one; a header that then fails to
    parse is not skipped for a lower one.
    """
    head = _LEADING_COMMENTS.sub("", value.split(";", 1)[0])
    if UNREADABLE.search(head):
        return None
    words = _ascii_words(head)
    return _id_token(words[0]) if words else None


def _words(segment: str) -> list[str]:
    """The white-space separated words of *segment*, quoted strings kept whole."""
    return [w for w in _split_outside_quotes(" ".join(_ascii_words(segment)), " ") if w]


def _result(segment: str) -> _Result | None:
    """One ``method=result ptype.property=value ...`` segment, or None when it is not one."""
    words = _words(segment)
    if not words or "=" not in words[0]:
        return None
    method, _eq, result = words[0].partition("=")
    method_name = _ascii_lower(method.strip())
    match = _METHOD.match(method_name) if method_name else None
    result = _ascii_lower(_unquote(result).strip()) or ""
    if match is None or result not in RESULT_VALUES:
        return None
    properties: dict[str, str] = {}
    for word in words[1:]:
        name, eq, value = word.partition("=")
        if not eq or len(properties) >= PROPERTIES_MAX:
            continue
        key = _ascii_lower(name.strip())
        if key:
            # Never cut: a cut value could compare equal to what it is not. The header is
            # at most HEADER_VALUE_MAX long, and normalize_domain refuses an over-long domain.
            properties.setdefault(key, _unquote(value).strip())
    return _Result(match.group(1), result, properties)


def _parse(value: str) -> tuple[str, list[_Result]] | None:
    """The ``authserv-id`` and results of one header value, or None when it cannot be read.

    A value holding a control, white space outside ASCII or a zero-width mark
    is unreadable as a whole: a word boundary there is one a mail server would
    not see, so no part of it can be trusted.
    """
    if UNREADABLE.search(value):
        return None
    text = _strip_comments(value)
    if text is None:
        return None
    segments = _split_outside_quotes(text, ";")
    authserv_id = _authserv_id(segments[0])
    if authserv_id is None:
        return None
    # Every segment is read (the header is at most HEADER_VALUE_MAX long), so no failure hides behind a cap.
    return authserv_id, [r for r in map(_result, segments[1:]) if r is not None]


# ---------------------------------------------------------------------------
# Domains and alignment
# ---------------------------------------------------------------------------


def _domain_part(value: str) -> str | None:
    """The part after the last ``@`` outside a quoted local part; None on unbalanced or stray quotes."""
    at = -1
    quoted = escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == "@" and not quoted:
            at = index
    if quoted:
        return None
    domain = value[at + 1 :]
    return None if '"' in domain else domain


def normalize_domain(value: str | None, *, idn: bool = False) -> str | None:
    """*value* as a lower-case ASCII domain (the part after ``@`` of an address); None when it is not one.

    A quoted local part may hold ``@`` and spaces; only the domain after it
    counts. With *idn*, a Unicode domain (from a ``From`` header) is turned into
    its A-labels; without it (values in ``Authentication-Results``, which
    servers write in A-labels) a non-ASCII domain is none.
    """
    if not value:
        return None
    text = value.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    part = _domain_part(text)
    if part is None:
        return None
    domain = part.strip().rstrip(".")
    if not domain.isascii():
        converted = _a_labels(domain) if idn else None
        if converted is None:
            return None
        domain = converted
    domain = domain.lower()
    if not domain or len(domain) > DOMAIN_MAX or not _DOMAIN.match(domain):
        return None
    if any(len(label) > LABEL_MAX for label in domain.split(".")):
        return None
    return domain


def _split_address(value: str) -> tuple[str, str] | None:
    """*value* as ``(local part, domain in lower-case A-labels)``; None when it is no address."""
    text = value.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    part = _domain_part(text)
    domain = normalize_domain(text, idn=True)
    if part is None or domain is None or len(part) >= len(text):
        return None
    local = text[: len(text) - len(part) - 1]
    return (local, domain) if local else None


def same_address(left: str | None, right: str | None) -> bool:
    """Whether *left* and *right* name the same mailbox, compared without Unicode case folding.

    ``str.casefold`` maps look-alikes onto ASCII (U+017F to ``s``, U+212A to
    ``k``, ``ß`` to ``ss``), so a different mailbox would "match". Domains
    compare as lower-case A-labels. Local parts compare lower-cased when both
    are ASCII, exactly otherwise. No alias folding: ``a+tag`` is another address.
    Never NFC-normalize the local parts: NFC maps U+212A to ``K`` too.
    """
    sides = [_split_address(value) if value else None for value in (left, right)]
    if sides[0] is None or sides[1] is None:
        return False
    (left_local, left_domain), (right_local, right_domain) = sides[0], sides[1]
    if left_domain != right_domain:
        return False
    left_ascii, right_ascii = _ascii_lower(left_local), _ascii_lower(right_local)
    if left_ascii is not None and right_ascii is not None:
        return left_ascii == right_ascii
    return left_local == right_local


def _a_labels(domain: str) -> str | None:
    """*domain* in A-labels by IDNA 2008 (non-transitional UTS #46: ``ß`` stays apart from ``ss``); None if invalid."""
    if _idna is None or len(domain) > 4 * DOMAIN_MAX:
        return None
    try:
        return _idna.encode(domain, uts46=True, transitional=False).decode("ascii")
    except _idna.IDNAError, UnicodeError, ValueError:
        return None


def _is_same_or_parent(signing: str, from_domain: str) -> bool:
    """Whether *signing* is *from_domain* or a parent of it with at least two labels."""
    if signing == from_domain:
        return True
    return "." in signing and from_domain.endswith("." + signing)


def _decisive(results: Sequence[_Result], method: str) -> _Result | None:
    """The result of *method* that counts: any ``fail`` wins, else the first."""
    found = [r for r in results if r.method == method]
    return next((r for r in found if r.result == "fail"), found[0] if found else None)


def _dmarc(results: Sequence[_Result]) -> tuple[str | None, str | None]:
    chosen = _decisive(results, "dmarc")
    if chosen is None:
        return None, None
    return chosen.result, normalize_domain(chosen.properties.get("header.from"))


def _aligned(
    from_domain: str | None,
    dmarc: str | None,
    dmarc_from: str | None,
    dkim: Iterable[tuple[str, str | None]],
    spf: tuple[str, str | None] | None,
) -> bool:
    if from_domain is None or dmarc == "fail":
        return False
    # Only the server's own header.from, readable and equal, aligns a DMARC pass.
    if dmarc == "pass" and dmarc_from == from_domain:
        return True
    if any(result == "pass" and domain and _is_same_or_parent(domain, from_domain) for result, domain in dkim):
        return True
    return spf is not None and spf[0] == "pass" and spf[1] == from_domain


def _trusted_header(
    values: Iterable[str], authserv_ids: frozenset[str]
) -> tuple[str, list[_Result]] | AuthResults | None:
    """The top-most header whose ``authserv-id`` is trusted; every other one is ignored.

    None when no header has a trusted id. Fails closed: a header above it whose
    id cannot be read, or the trusted header itself failing to parse, ends the
    search with :data:`UNREADABLE_RESULTS`. A lower header is never read
    instead (it may be the sender's forgery).
    """
    values = list(values)
    for index, value in enumerate(values):
        candidate = candidate_authserv_id(value)
        if candidate is None:
            below = (candidate_authserv_id(v) for v in values[index + 1 :])
            return UNREADABLE_RESULTS if any(c in authserv_ids for c in below) else None
        if candidate not in authserv_ids:
            continue
        parsed = _parse(value)
        return parsed if parsed is not None and parsed[0] == candidate else UNREADABLE_RESULTS
    return None


def read_auth_results(mail: ParsedMail, authserv_ids: Iterable[str]) -> AuthResults:
    """The trusted authentication results of *mail*, or :data:`UNTRUSTED`."""
    trusted_ids = frozenset(i.strip().lower() for i in authserv_ids if i and i.strip())
    if not trusted_ids:
        return UNTRUSTED
    found = _trusted_header(mail.headers.values("Authentication-Results"), trusted_ids)
    if found is None:
        return UNTRUSTED
    if isinstance(found, AuthResults):
        return found
    authserv_id, results = found
    dmarc, dmarc_from = _dmarc(results)
    dkim_results = [r for r in results if r.method == "dkim"][:RESULTS_MAX]
    dkim = tuple((r.result, normalize_domain(r.properties.get("header.d"))) for r in dkim_results)
    spf_result = _decisive(results, "spf")
    spf = (spf_result.result, normalize_domain(spf_result.properties.get("smtp.mailfrom"))) if spf_result else None
    from_domain = normalize_domain(mail.from_address, idn=True) if mail.from_address else None
    return AuthResults(
        trusted=True,
        authserv_id=authserv_id,
        dmarc=dmarc,
        dkim=dkim,
        spf=spf,
        aligned_pass=_aligned(from_domain, dmarc, dmarc_from, dkim, spf),
        dmarc_from=dmarc_from,
    )


__all__ = [
    "UNREADABLE_RESULTS",
    "UNTRUSTED",
    "AuthResults",
    "candidate_authserv_id",
    "normalize_domain",
    "read_auth_results",
    "same_address",
]
