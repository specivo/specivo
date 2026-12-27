"""The SQL statements that may name tables of schema ``conv`` and of the core schema together.

No statement joins the two schemas except those listed here. Each one marks
itself with :func:`tagged` (a comment ``/* conv-join:<name> */`` right after
its ``SELECT``), and the boundary test
(``tests/integration/test_conversations_boundary.py``) records the SQL of a
run over every conversations service and fails on a statement that names
both schemas when:

- it carries no tag, or a tag not listed here;
- it names a ``conv`` table that none of its tags allows;
- it names none of the core tables its tags declare (a tag copied onto an
  unrelated statement).

The list is the to-do list of the move to a separate database (wiki
``conversations-design-storage-and-scaling``, section 7, step 2: it must be
empty before that step is done); each entry says what it becomes there.
Keep it short: prefer two queries (core ids first, then ``conv`` by those
ids) to a new entry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.sql import Select

TAG_PREFIX = "conv-join:"


@dataclass(frozen=True, slots=True)
class CrossSchemaJoin:
    """One allowed statement shape: the ``conv`` tables it may name, the core tables it joins them with."""

    conv_tables: frozenset[str]
    core_tables: frozenset[str]
    reason: str
    later: str


ALLOWED: dict[str, CrossSchemaJoin] = {
    "passage_link_order": CrossSchemaJoin(
        conv_tables=frozenset({"excerpt_parts", "passages"}),
        core_tables=frozenset({"passage_links"}),
        reason=(
            "Links paged in the reading order of their excerpts' first passages (a meeting's links, the quotes "
            "of an issue or a page): passage positions change with every split, merge and delete."
        ),
        later=(
            "The links carry the position of their excerpt's first passage, kept by the excerpt hooks that "
            "already follow a split, merge or delete (an outbox event from conv), so the list is ordered in "
            "core alone."
        ),
    ),
    "external_participant_use": CrossSchemaJoin(
        conv_tables=frozenset({"speakers", "conversations", "conversation_members"}),
        core_tables=frozenset({"external_participants", "meetings"}),
        reason=(
            "Whether an external participant is named by a transcript of a meeting, or by a chat, the reader "
            "may (not) open: part of the directory's visibility clause, which pages and counts in SQL."
        ),
        later=(
            "Core keeps the ids of the external participants each conversation names (an outbox event when a "
            "speaker mapping changes), and the clause reads that core table."
        ),
    ),
}


def comment(name: str) -> str:
    """The SQL comment that marks a statement as the allowed join *name*."""
    if name not in ALLOWED:
        raise KeyError(f"{name!r} is not an allowed cross-schema join")
    return f"/* {TAG_PREFIX}{name} */"


def tagged[S: Select[Any]](stmt: S, name: str) -> S:
    """*stmt* marked as the allowed join *name* (KeyError for a name not listed)."""
    return stmt.prefix_with(comment(name))
