"""The values of the item ref grammar: a parsed ref, its anchor, and why a text is not a ref.

The grammar itself (which schemes exist, what each body looks like) is the
item-type registry's (:mod:`specivo.services.entity_link_types`): it parses
with :func:`~specivo.services.entity_link_types.parse_item_ref` and formats
with :func:`~specivo.services.entity_link_types.format_item_ref`. This module
holds only what both sides share and what needs no registry:

- :class:`ItemRef`: a parsed ref, ``type`` plus what names the item and an
  optional :class:`Anchor` inside it;
- :class:`RefError`: why a text is not a ref (a ``ValueError``, with a code);
- :func:`split_endings`: the ``#<anchor>`` and the reserved ``@<time>``
  endings, split off the body.

The grammar::

    ref     = body [ "#" anchor ] [ "@" time ]
    body    = [ "issue:" ] KEY "-" N          an issue          ACME-12
            | "wiki:" KEY "/" slug            a wiki page       wiki:ACME/release-process
            | "meeting:" KEY "/" N            a meeting         meeting:ACME/12
            | "chat:" KEY "/" N               a chat            chat:ACME/7
            | "decision:" KEY "/" N           a decision        decision:ACME/12
            | "attachment:" N | "commit:" SHA | "pr:" N
            | "version:" KEY "/" name-or-id   a version         version:ACME/1.4.0
            | "sprint:" KEY "/" name-or-id    a sprint          sprint:ACME/Sprint 12
            | "pattern:" KEY "/" N            a recurring pattern  pattern:ACME/3
    anchor  = "p" N                           a passage of a meeting, a message of a chat  meeting:ACME/12#p41
            | N                               a comment of an issue/page  ACME-12#3, wiki:ACME/slug#2
    time    = reserved for point-in-time refs (metric weeks): parsed and refused for now

Schemes and keys are read in any case; the canonical form has the scheme in
lower case and the project key in upper case. ``KEY`` is a project key or a
retired key of a renamed project (an alias): which project it names is
decided by :mod:`specivo.services.project_keys`, never here. Versions, sprints
and patterns are in the grammar but not in the link graph
(:mod:`specivo.services.plan_refs`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from specivo.services.wiki_utils import slugify

#: Anchor kinds.
ANCHOR_PASSAGE = "passage"
ANCHOR_COMMENT = "comment"

#: The largest number a ref may carry (``int4``, the columns' type).
MAX_NUMBER = 2_147_483_647
#: The longest ref text read at all.
MAX_REF_CHARS = 512

#: A project key as written in a ref or a ``[[KEY:Page]]`` link: a current key or a retired alias, any case.
PROJECT_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,127}")

#: :class:`RefError` codes.
MALFORMED = "malformed"
UNKNOWN_TYPE = "unknown_type"
ANCHOR_NOT_ALLOWED = "anchor_not_allowed"
UNSUPPORTED_TIME = "unsupported_time"


class RefError(ValueError):
    """A text that is not a ref of the grammar; ``code`` says why (one of the codes above)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Anchor:
    """A place in an item: a meeting's passage or a chat's message (``p41``), a comment of an issue or page (``3``)."""

    kind: str
    number: int

    @property
    def text(self) -> str:
        """The anchor as written after ``#``."""
        return f"p{self.number}" if self.kind == ANCHOR_PASSAGE else str(self.number)


@dataclass(frozen=True, slots=True)
class ItemRef:
    """A parsed ref: the item type, its project key as written (upper case), what names it, and an anchor.

    ``key`` is the item's own part: the issue number, the wiki slug (as
    written), the meeting number, the attachment or pull request id, or the
    commit SHA (lower case). ``project_key`` is None for the types without
    one (attachment, commit, pull request).
    """

    type: str
    project_key: str | None
    key: Any
    anchor: Anchor | None = None

    @property
    def item(self) -> ItemRef:
        """The ref without its anchor: the item itself."""
        return self if self.anchor is None else ItemRef(self.type, self.project_key, self.key)

    @property
    def text(self) -> str:
        """The canonical text of the ref (``format_item_ref``)."""
        from specivo.services.entity_link_types import format_item_ref

        return format_item_ref(self)

    def __str__(self) -> str:
        return self.text


def parse_number(text: str, what: str) -> int:
    """A positive number of at most :data:`MAX_NUMBER` written in ASCII digits; else ``RefError``."""
    if not (text.isascii() and text.isdigit()) or len(text) > 10 or not 0 < int(text) <= MAX_NUMBER:
        raise RefError(MALFORMED, f"{what} must be a positive number")
    return int(text)


def as_row_id(text: str) -> int | None:
    """*text* as a row id when it is one (a positive number of at most :data:`MAX_NUMBER`), else None."""
    try:
        return parse_number(text, "An id")
    except RefError:
        return None


def split_endings(text: str) -> tuple[str, str | None]:
    """``(body, anchor text or None)`` of a ref; ``RefError`` for a time ending or an empty part.

    The ``@<time>`` ending is reserved: it is recognised so that no body or
    anchor ever claims an ``@``, and refused (``unsupported_time``) until
    point-in-time refs exist.
    """
    if len(text) > MAX_REF_CHARS:
        raise RefError(MALFORMED, f"A ref is at most {MAX_REF_CHARS} characters")
    text = text.strip()
    if "@" in text:
        raise RefError(UNSUPPORTED_TIME, "Point-in-time refs (ending in @<time>) are not supported yet")
    body, sep, anchor = text.partition("#")
    body = body.strip()
    if not body:
        raise RefError(MALFORMED, "A ref needs an item before any anchor")
    if not sep:
        return body, None
    anchor = anchor.strip()
    if not anchor:
        raise RefError(MALFORMED, "An anchor follows '#': p<number> for a passage, <number> for a comment")
    return body, anchor


def parse_anchor(text: str) -> Anchor:
    """``p41`` (a passage) or ``3`` (a comment); ``RefError`` for anything else."""
    if text[:1] in ("p", "P"):
        return Anchor(ANCHOR_PASSAGE, parse_number(text[1:], "A passage anchor"))
    return Anchor(ANCHOR_COMMENT, parse_number(text, "A comment anchor"))


def split_project_prefix(title: str) -> tuple[str, str] | None:
    """``("OTHER", "Some Page")`` of a wiki link target ``OTHER:Some Page`` (or ``other: Some Page``); else None.

    Only the form is read here: whether ``OTHER`` names a project is
    :mod:`specivo.services.project_keys`'s answer, and a caller that finds no
    project keeps the whole text as a page title of its own wiki. A rest that
    makes no slug (``KEY: !!!``) is no prefix either.
    """
    key, sep, rest = title.partition(":")
    key, rest = key.strip(), rest.strip()
    if not sep or not slugify(rest) or PROJECT_KEY_RE.fullmatch(key) is None:
        return None
    return key.upper(), rest


def canonical_ref(text: str) -> str:
    """*text* in canonical form when it is an item ref (``format_item_ref``); otherwise trimmed (a hub ref, a typo)."""
    from specivo.services.entity_link_types import format_item_ref, parse_item_ref

    try:
        return format_item_ref(parse_item_ref(text))
    except ValueError:
        return text.strip()
