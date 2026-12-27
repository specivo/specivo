"""Which field values of a mirrored issue were last taken from the forge: ``mirrored_issues.applied``.

``applied`` holds two sets of fingerprints, never text::

    {"taken":  {"subject": "...", "description": "..."},
     "latest": {"subject": "...", "description": "..."}}

- ``taken``: the value Specivo last took over from the forge. While the
  issue's own value still has this fingerprint nobody changed it here, and a
  change on the forge may replace it.
- ``latest``: the newest value seen on the forge, taken or not. A field whose
  ``latest`` is not the issue's value *differs* (:func:`differing_fields`).

A fingerprint is a SHA-256 of the text as Specivo would store it, without
format characters, with ``\\n`` line ends, trimmed: saving the edit form
unchanged, or an editor dropping the zero-width space after an ``@``, is not
a team edit.

A row can hold more keys. ``moved_to`` marks a row left behind under the
old forge id of a transferred issue; it is the id of the row that moved on.
``gone`` marks a link whose issue went to a repository Specivo does not name.
``marks`` makes the row a marker, not a link: per integration id, how that
integration said the forge issue ended before it was mirrored.
``moved_at`` is when the forge issue of a link that moved along was transferred.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from specivo.services.mention_text import strip_format_characters

SUBJECT = "subject"
DESCRIPTION = "description"
FIELDS = (SUBJECT, DESCRIPTION)

TAKEN = "taken"
LATEST = "latest"
MOVED_TO = "moved_to"
GONE = "gone"
MOVED_AT = "moved_at"
MARKS = "marks"


def fingerprint(value: str | None) -> str:
    """The fingerprint of a field's text; None and blank text have the same one."""
    text = strip_format_characters(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def fingerprints(values: Mapping[str, str | None]) -> dict[str, str]:
    return {name: fingerprint(value) for name, value in values.items()}


def initial(values: Mapping[str, str | None]) -> dict[str, Any]:
    """``applied`` of an issue created with *values*."""
    prints = fingerprints(values)
    return {TAKEN: prints, LATEST: dict(prints)}


def differing_fields(applied: Mapping[str, Any] | None, issue: Any) -> list[str]:
    """The fields of *issue* whose newest forge value is another one; none for a row without fingerprints."""
    latest = (applied or {}).get(LATEST) or {}
    return [name for name in FIELDS if name in latest and latest[name] != fingerprint(getattr(issue, name))]
