"""Refs of plans: versions, sprints and recurring patterns, in the item ref grammar.

These refs name things the agenda lists (``specivo_agenda``, ``GET /api/v1/agenda/``)
so that an agent can pass them on the way it passes issue refs:

- ``version:ACME/1.4.0``: a version, by its name in its project (the text the
  link graph already prints and takes as a root); ``version:ACME/<id>`` also
  names it by its id when no version of the project has that name;
- ``sprint:ACME/Sprint 12``: a sprint, the same way (by name, else by id);
- ``pattern:ACME/3``: a recurring pattern, by its id (patterns have no
  number of their own in a project).

They are part of the grammar (:func:`~specivo.services.entity_link_types.parse_item_ref`
and :func:`~specivo.services.entity_link_types.format_item_ref` read and
write them) but not nodes of the link graph: versions and sprints are hubs
there (``entity_link_nodes``) and patterns are not in it. So their handlers
live here, in :data:`REF_ONLY_TYPES`, and not in ``ITEM_TYPES``. Which of
them a reader may open is :mod:`specivo.services.ref_resolution_plans`.

A name the grammar cannot carry (one with ``#`` or ``@``, with space around
it, or with a control, format or line-separator character) gets its ref by id
instead (:func:`version_ref`, :func:`sprint_ref`).
"""

from __future__ import annotations

import unicodedata
from typing import Any, ClassVar, override

from specivo.services.entity_link_refs import MALFORMED, ItemRef, RefError, parse_number
from specivo.services.entity_link_types import ItemType, keyed_body

#: Unicode categories a name in a ref may not hold: controls, format characters, line and paragraph separators.
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})

VERSION_REF = "version"
SPRINT_REF = "sprint"
PATTERN_REF = "recurring_pattern"


class _NamedPlanType(ItemType):
    """A version or a sprint: ``<scheme>:KEY/<name or id>``; the key part is kept as written (a string)."""

    example: ClassVar[str] = ""

    @override
    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        message = f"A {self.scheme} ref is {self.scheme}:KEY/<name>, e.g. {self.scheme}:ACME/{self.example}"
        project_key, name = keyed_body(rest, message)
        name = name.strip()
        if not name:
            raise RefError(MALFORMED, message)
        return project_key, name

    @override
    def format_body(self, project_key: str | None, key: Any) -> str:
        return f"{(project_key or '').upper()}/{key}"


class VersionRefType(_NamedPlanType):
    name = VERSION_REF
    scheme = "version"
    example = "1.4.0"


class SprintRefType(_NamedPlanType):
    name = SPRINT_REF
    scheme = "sprint"
    example = "Sprint 12"


class PatternRefType(ItemType):
    """A recurring pattern: ``pattern:KEY/<id>``."""

    name = PATTERN_REF
    scheme = "pattern"

    @override
    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        project_key, number = keyed_body(rest, "A pattern ref is pattern:KEY/<id>, e.g. pattern:ACME/3")
        return project_key, parse_number(number.strip(), "A pattern id")

    @override
    def format_body(self, project_key: str | None, key: Any) -> str:
        return f"{(project_key or '').upper()}/{key}"


_HANDLERS = (VersionRefType(), SprintRefType(), PatternRefType())
#: The ref-only types (see the module docstring), by type name.
REF_ONLY_TYPES: dict[str, ItemType] = {handler.name: handler for handler in _HANDLERS}
#: The same, by scheme (``version``).
BY_SCHEME: dict[str | None, ItemType] = {handler.scheme: handler for handler in _HANDLERS}


def _named_ref(node_type: str, project_key: str, name: str, row_id: int) -> str:
    """``<scheme>:KEY/<name>``, or ``<scheme>:KEY/<id>`` when the grammar would not read *name* back."""
    from specivo.services.entity_link_types import item_ref, parse_item_ref

    if any(unicodedata.category(char) in _UNSAFE_CATEGORIES for char in name):
        # A control, format or line-separator character would break an agent's one-line output.
        return item_ref(node_type, project_key, str(row_id))
    text = item_ref(node_type, project_key, name)
    try:
        if parse_item_ref(text) == ItemRef(node_type, project_key.upper(), name):
            return text
    except RefError:
        pass
    return item_ref(node_type, project_key, str(row_id))


def version_ref(project_key: str, name: str, version_id: int) -> str:
    """``version:ACME/1.4.0`` (by id when the name cannot be written in a ref)."""
    return _named_ref(VERSION_REF, project_key, name, version_id)


def sprint_ref(project_key: str, name: str, sprint_id: int) -> str:
    """``sprint:ACME/Sprint 12`` (by id when the name cannot be written in a ref)."""
    return _named_ref(SPRINT_REF, project_key, name, sprint_id)


def pattern_ref(project_key: str, pattern_id: int) -> str:
    """``pattern:ACME/3``."""
    from specivo.services.entity_link_types import item_ref

    return item_ref(PATTERN_REF, project_key, pattern_id)
