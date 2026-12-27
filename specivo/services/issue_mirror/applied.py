"""Which field values of a mirrored issue were last taken from the forge: ``mirrored_issues.applied``.

``applied`` holds two sets of fingerprints, never text::

    {"taken":  {"subject": "...", "description": "..."},
     "latest": {"subject": "...", "description": "..."}}

- ``taken``: the value Specivo last took over from the forge. While the
  issue's own value still has this fingerprint nobody changed it here, and a
  change on the forge may replace it.
- ``latest``: the newest value seen on the forge, taken or not. A field whose
  ``latest`` is not the issue's value *differs* (:func:`differing_fields`).

The fields rules set (:data:`MAPPED`) are kept the same way, by the id they
hold: ``taken`` is what the mirror gave the issue, ``latest`` only there while
a rule sets the field. :func:`may_replace` is the one place that says whether
a field is still the mirror's to change.

A fingerprint is a SHA-256 of the text as Specivo would store it, without
format characters, with ``\\n`` line ends, trimmed: saving the edit form
unchanged, or an editor dropping the zero-width space after an ``@``, is not
a team edit.

A row can hold more keys. ``seen`` is what was last known of the forge
issue's labels, type, milestone, assignees, Priority and state, as
fingerprints (:class:`.mapping.Picture`). ``tags`` lists the ids of the tags
the mirror added (:func:`tag_changes`). ``bot`` is there when a bot opened
the issue, ``private`` when the mirror created it private (:func:`kept_out`).
``moved_to`` marks a row left behind under the old forge id of a transferred
issue; it is the id of the row that moved on.
``gone`` marks a link whose issue went to a repository Specivo does not name.
``marks`` makes the row a marker, not a link: per integration id, how that
integration said the forge issue ended before it was mirrored.
``moved_at`` is when the forge issue of a link that moved along was transferred.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Set
from dataclasses import dataclass
from typing import Any

from specivo.services.mention_text import strip_format_characters

SUBJECT = "subject"
DESCRIPTION = "description"
TEXTS = (SUBJECT, DESCRIPTION)
#: The fields rules can set, with the issue's attribute (and history key) that holds each one's id.
MAPPED = {
    "tracker": "tracker_id",
    "priority": "priority_id",
    "status": "status_id",
    "assignee": "assigned_to_id",
    "version": "fixed_version_id",
}
FIELDS = (*TEXTS, *MAPPED)

TAKEN = "taken"
LATEST = "latest"
MOVED_TO = "moved_to"
GONE = "gone"
MOVED_AT = "moved_at"
MARKS = "marks"
SEEN = "seen"
TAGS = "tags"
BOT = "bot"
PRIVATE = "private"


def fingerprint(value: str | int | None) -> str:
    """The fingerprint of a field's text or id; None and blank text have the same one."""
    text = strip_format_characters(str(value or "")).replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def fingerprints(values: Mapping[str, str | int | None]) -> dict[str, str]:
    return {name: fingerprint(value) for name, value in values.items()}


def current(issue: Any, name: str) -> str:
    """The fingerprint of what *issue* holds in the field *name*."""
    return fingerprint(getattr(issue, MAPPED.get(name, name)))


def initial(issue: Any, by_rule: Set[str]) -> dict[str, Any]:
    """``applied`` of the new *issue*; *by_rule*: the fields a rule set, which are the forge's as its texts are."""
    taken = {name: current(issue, name) for name in FIELDS}
    return {TAKEN: taken, LATEST: {name: taken[name] for name in FIELDS if name in TEXTS or name in by_rule}}


def may_replace(*, holds: str, taken: str | None, latest: str | None, incoming: str) -> bool:
    """Whether the mirror may put another value into a field, by the fingerprints. The team wins per field.

    - *holds*: what the issue has now; *taken*: what the mirror last put there
      (None when that is not known); *latest*: the forge's value before this
      event; *incoming*: its value now.

    The field is the mirror's while it holds what the mirror put there, and
    again once someone gave it the forge's own value. Any other value is the
    team's, and so is one whose origin is not known.
    """
    return holds in (taken, latest, incoming)


def kept_out(names: Set[str], *, held_back: bool, is_private: bool, created_private: bool) -> set[str]:
    """Which of the mapped fields *names* the forge may not change on this issue, whoever set them last.

    - *held_back*: the values come from a private repository and the issue is
      open to everybody. Only the status passes, like the comment that says
      the issue was closed.
    - The assignee of a private issue can see it. When the team made the issue
      private (it was not *created_private*), nobody on the forge chooses who
      that is.
    """
    if held_back:
        return set(names - {"status"})
    return set(names & {"assignee"}) if is_private and not created_private else set()


@dataclass(frozen=True, slots=True)
class TagChanges:
    add: frozenset[int]
    remove: frozenset[int]
    #: The tags that are the mirror's afterwards.
    given: frozenset[int]


def tag_changes(*, wanted: Set[int], given: Set[int], present: Set[int]) -> TagChanges:
    """What the mirror may do to the tags of an issue. The team wins per tag.

    *wanted* by the rules now, *given* by the mirror before, *present* on the
    issue. A tag someone else added is never removed, and one the mirror gave
    that someone took off does not come back while the rules still want it.
    """
    add = frozenset(wanted - given - present)
    dropped = given - wanted
    return TagChanges(add=add, remove=frozenset(dropped & present), given=frozenset((given - dropped) | add))


def differing_fields(applied: Mapping[str, Any] | None, issue: Any) -> list[str]:
    """The fields of *issue* whose newest forge value is another one; none for a row without fingerprints."""
    latest = (applied or {}).get(LATEST) or {}
    return [name for name in FIELDS if name in latest and latest[name] != current(issue, name)]
