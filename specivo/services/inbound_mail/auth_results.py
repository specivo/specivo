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

- ``dmarc=pass`` (and the server's ``header.from``, when it names one, is the
  ``From`` domain);
- or a ``dkim=pass`` whose ``header.d`` is the ``From`` domain or a parent
  domain of it (at least two labels, so never a bare top-level domain);
- or an ``spf=pass`` whose ``smtp.mailfrom`` domain is the ``From`` domain;

and never when DMARC failed or the message has no single ``From`` address.
The core only records this; what a failure means is the handler's decision.

Pure: no database, no network, no DNS. The header is sender-controlled text,
so the reader is linear, bounded (:data:`RESULTS_MAX` results, values cut to
:data:`VALUE_MAX`) and never raises on malformed input: what it cannot read
counts as absent.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from specivo.services.inbound_mail.parsing import ParsedMail

#: Results read from the trusted header at most; the rest is ignored.
RESULTS_MAX = 50
#: Properties read per result at most.
PROPERTIES_MAX = 20
#: The longest domain or value kept.
VALUE_MAX = 255
#: Result values RFC 8601 and its method registries define; anything else reads as absent.
RESULT_VALUES = frozenset(
    {"pass", "fail", "softfail", "neutral", "none", "temperror", "permerror", "policy", "hardfail"}
)
#: Comment nesting read at most; a deeper comment makes the header unreadable.
_COMMENT_DEPTH_MAX = 8

# An escaped character, a quote, a parenthesis, or a run of anything else.
_PIECE = re.compile(r'\\.|["()]|[^\\"()]+', re.DOTALL)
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

    def to_json(self) -> dict[str, Any]:
        """The value stored in ``inbound_messages.auth_results``."""
        return {
            "trusted": self.trusted,
            "authserv_id": self.authserv_id,
            "dmarc": self.dmarc,
            "dkim": [[result, domain] for result, domain in self.dkim],
            "spf": list(self.spf) if self.spf else None,
            "aligned_pass": self.aligned_pass,
        }


#: Nothing trusted: no configured id, or no header from one.
UNTRUSTED = AuthResults()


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


def _authserv_id(first: str) -> str | None:
    """The ``authserv-id`` of the header's first segment (an optional version may follow it)."""
    words = first.split()
    if not words or len(words) > 2:
        return None
    token = _unquote(words[0]).strip().lower()
    return token if _TOKEN.match(token) and len(token) <= VALUE_MAX else None


def _result(segment: str) -> _Result | None:
    """One ``method=result ptype.property=value ...`` segment, or None when it is not one."""
    words = segment.split()
    if not words or "=" not in words[0]:
        return None
    method, _eq, result = words[0].partition("=")
    match = _METHOD.match(method.strip().lower())
    result = _unquote(result).strip().lower()
    if match is None or result not in RESULT_VALUES:
        return None
    properties: dict[str, str] = {}
    for word in words[1:]:
        name, eq, value = word.partition("=")
        if not eq or len(properties) >= PROPERTIES_MAX:
            continue
        properties.setdefault(name.strip().lower(), _unquote(value).strip()[:VALUE_MAX])
    return _Result(match.group(1), result, properties)


def _parse(value: str) -> tuple[str, list[_Result]] | None:
    """The ``authserv-id`` and results of one header value, or None when it cannot be read."""
    text = _strip_comments(value)
    if text is None:
        return None
    segments = _split_outside_quotes(text, ";")
    authserv_id = _authserv_id(segments[0])
    if authserv_id is None:
        return None
    results: list[_Result] = []
    for segment in segments[1:]:
        result = _result(segment)
        if result is not None:
            results.append(result)
            if len(results) >= RESULTS_MAX:
                break
    return authserv_id, results


# ---------------------------------------------------------------------------
# Domains and alignment
# ---------------------------------------------------------------------------


def normalize_domain(value: str | None) -> str | None:
    """*value* as a lower-case domain (the part after ``@`` of an address); None when it is not one."""
    if not value:
        return None
    domain = value.strip().strip("<>").rpartition("@")[2].strip().rstrip(".").lower()
    if not domain or len(domain) > VALUE_MAX or not _DOMAIN.match(domain):
        return None
    return domain


def _is_same_or_parent(signing: str, from_domain: str) -> bool:
    """Whether *signing* is *from_domain* or a parent of it with at least two labels."""
    if signing == from_domain:
        return True
    return "." in signing and from_domain.endswith("." + signing)


def _dmarc(results: Sequence[_Result]) -> tuple[str | None, str | None]:
    found = [r for r in results if r.method == "dmarc"]
    if not found:
        return None, None
    chosen = next((r for r in found if r.result == "fail"), found[0])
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
    if dmarc == "pass" and dmarc_from in (None, from_domain):
        return True
    if any(result == "pass" and domain and _is_same_or_parent(domain, from_domain) for result, domain in dkim):
        return True
    return spf is not None and spf[0] == "pass" and spf[1] == from_domain


def _trusted_header(values: Iterable[str], authserv_ids: frozenset[str]) -> tuple[str, list[_Result]] | None:
    """The top-most header whose ``authserv-id`` is trusted; every other one is ignored."""
    for value in values:
        parsed = _parse(value)
        if parsed is not None and parsed[0] in authserv_ids:
            return parsed
    return None


def read_auth_results(mail: ParsedMail, authserv_ids: Iterable[str]) -> AuthResults:
    """The trusted authentication results of *mail*, or :data:`UNTRUSTED`."""
    trusted_ids = frozenset(i.strip().lower() for i in authserv_ids if i and i.strip())
    if not trusted_ids:
        return UNTRUSTED
    found = _trusted_header(mail.headers.values("Authentication-Results"), trusted_ids)
    if found is None:
        return UNTRUSTED
    authserv_id, results = found
    dmarc, dmarc_from = _dmarc(results)
    dkim = tuple((r.result, normalize_domain(r.properties.get("header.d"))) for r in results if r.method == "dkim")
    spf_result = next((r for r in results if r.method == "spf"), None)
    spf = (spf_result.result, normalize_domain(spf_result.properties.get("smtp.mailfrom"))) if spf_result else None
    from_domain = normalize_domain(mail.from_address) if mail.from_address else None
    return AuthResults(
        trusted=True,
        authserv_id=authserv_id,
        dmarc=dmarc,
        dkim=dkim,
        spf=spf,
        aligned_pass=_aligned(from_domain, dmarc, dmarc_from, dkim, spf),
        dmarc_from=dmarc_from,
    )


__all__ = ["UNTRUSTED", "AuthResults", "normalize_domain", "read_auth_results"]
