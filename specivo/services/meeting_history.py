"""The History tab of a meeting: transcript revisions as rows a person reads, with a word diff of each edit.

Pure functions over :class:`PassageRevisionOut` (already read for the reader,
redactions applied): no reads, no writes.

- **Who** made the change, and for an agent the person it acted for
  (``on_behalf_of``) or that it acted for nobody (``autonomous``). A
  person's own key names that person twice, so it reads as the person alone.
- **What**: the action, the passages it involved (``details.numbers``), and
  the change itself: a word diff of the old and new text for an edit, the
  speaker labels for a speaker change, the text a split cut off, the text a
  merge made (the joined passage), the text a delete removed.
- **Redaction**: a ``redact`` row names its redaction (``redaction_id``) and
  whether its hidden text was purged (``purged``) or the redaction undone
  (``undone``), for the purge and undo actions. An ``unredact`` row carries
  the words it could not put back into the passage, if any, as its text.
- **Diff**: words and the spaces between them are compared
  (``difflib.SequenceMatcher``), so a corrected word shows as one word
  removed and one added, not as a changed line. The segments are plain
  text; the template prints them escaped.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from datetime import datetime

    from specivo.conversations.schemas.transcript_review import PassageRevisionOut

DiffOp = Literal["same", "removed", "added"]

#: Common punctuation: one token each. Everything else that is not a space belongs to a word, so combining
#: marks (Thai vowels and tones, accents) stay with their letters and a diff never cuts a character apart.
_PUNCT = r""".,;:!?"'()\[\]{}<>/\\|«»“”‘’…–—-"""
#: Words, runs of spaces, and single punctuation marks: the units the diff compares.
_TOKENS = re.compile(rf"\s+|[^\s{_PUNCT}]+|[{_PUNCT}]")
#: Above this many tokens on either side the diff shows the old and the new text whole (difflib is quadratic).
DIFF_MAX_TOKENS = 4000


@dataclass(frozen=True, slots=True)
class DiffPart:
    """A run of text that stayed, was removed, or was added."""

    op: DiffOp
    text: str


@dataclass(frozen=True, slots=True)
class HistoryRow:
    """One change as the History tab shows it."""

    action: str
    who: str
    on_behalf_of: str
    autonomous: bool
    via_agent: bool
    created_at: datetime
    passage_number: int | None
    numbers: tuple[int, ...]
    redacted: bool
    diff: tuple[DiffPart, ...] = ()
    old_speaker: str = ""
    new_speaker: str = ""
    extra_text: str = ""
    new_number: int | None = None
    merged_number: int | None = None
    redaction_id: str = ""
    purged: bool = False
    undone: bool = False


def word_diff(old: str, new: str) -> tuple[DiffPart, ...]:
    """The changes from *old* to *new*, word by word; adjacent runs of one kind are joined."""
    a, b = _TOKENS.findall(old), _TOKENS.findall(new)
    if len(a) > DIFF_MAX_TOKENS or len(b) > DIFF_MAX_TOKENS:
        return tuple(p for p in (DiffPart("removed", old), DiffPart("added", new)) if p.text)
    parts: list[DiffPart] = []

    def put(op: DiffOp, text: str) -> None:
        if not text:
            return
        if parts and parts[-1].op == op:
            parts[-1] = DiffPart(op, parts[-1].text + text)
        else:
            parts.append(DiffPart(op, text))

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            put("same", "".join(a[i1:i2]))
            continue
        put("removed", "".join(a[i1:i2]))
        put("added", "".join(b[j1:j2]))
    return tuple(parts)


def _text(details: dict[str, object], key: str) -> str:
    value = details.get(key)
    return value if isinstance(value, str) else ""


def _number(details: dict[str, object], key: str) -> int | None:
    value = details.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _numbers(details: dict[str, object]) -> tuple[int, ...]:
    raw = details.get("numbers")
    return tuple(n for n in raw if isinstance(n, int)) if isinstance(raw, list) else ()


def _actor(rev: PassageRevisionOut, someone: str) -> tuple[str, str, bool]:
    """Who made *rev*, whom they acted for ("" for nobody else), and whether it was an agent."""
    who = rev.user.name if rev.user else someone
    acting_for = rev.on_behalf_of
    # A person's own key names that person as the one acted for: that is the person, not an agent.
    # Told by the reader (``own_key``), not by the ids: a user the reader may not see has none.
    on_behalf = acting_for.name if acting_for is not None and not rev.own_key else ""
    return who, on_behalf, rev.via_api_key and not rev.own_key


def history_row(rev: PassageRevisionOut, someone: str) -> HistoryRow:
    """*rev* as a row; *someone* names a user the reader may not see (or a deleted one)."""
    details: dict[str, object] = dict(rev.details or {})
    who, on_behalf, via_agent = _actor(rev, someone)
    diff = word_diff(rev.old_text or "", rev.new_text or "") if rev.action == "edit_text" else ()
    extra = {
        "split": _text(details, "second_text"),
        "merge": rev.new_text or "",
        "delete": rev.old_text or "",
        "unredact": rev.new_text or "",
    }.get(rev.action, "")
    redact = rev.action == "redact"
    return HistoryRow(
        action=rev.action,
        who=who,
        on_behalf_of=on_behalf,
        autonomous=rev.autonomous,
        via_agent=via_agent,
        created_at=rev.created_at,
        passage_number=rev.passage_number,
        numbers=_numbers(details),
        redacted=rev.redacted,
        diff=diff,
        old_speaker=_text(details, "old_speaker"),
        new_speaker=_text(details, "new_speaker"),
        extra_text=extra,
        new_number=_number(details, "new_number"),
        merged_number=_number(details, "merged_number"),
        redaction_id=_text(details, "redaction_id") if redact else "",
        purged=redact and details.get("purged") is True,
        undone=redact and details.get("undone") is True,
    )


def history_rows(revisions: list[PassageRevisionOut], someone: str) -> list[HistoryRow]:
    return [history_row(rev, someone) for rev in revisions]
