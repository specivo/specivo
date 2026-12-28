"""SQL gate that keeps search rows to projects with a module switched on.

Raw search SQL decides visibility with fragments (``search_service``). A
content type whose permission belongs to a module (wiki pages to ``wiki``,
meeting passages to ``meetings``) must also be hidden, from everyone and
admins included, in a project where that module is off: the rule that
``permission_service.projects_granting(..., module=True)`` applies to ORM
queries. ``ModuleGate`` is that rule as one SQL predicate, so each
module-gated type adds one gate instead of its own hand-written check.

The ids of the projects with the module on are read when the query is
built (:meth:`ModuleGate.params`) and bound as one array parameter; the
predicate interpolates only an alias-qualified column name, checked
against a strict pattern. Nothing is cached, so switching a module on or
off takes effect on the next search, with no reindex.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import EnabledModule
from specivo.services.permission_catalogue import PERMISSION_MODULES, permission_module
from specivo.services.permission_service import Permission

#: ``alias.column`` or ``column``: lower-case SQL identifiers, nothing else (always ``fullmatch``).
_COLUMN_RE = re.compile(r"[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?")

#: Every module some permission depends on.
_KNOWN_MODULES: frozenset[str] = frozenset(m for m in PERMISSION_MODULES.values() if m is not None)


@dataclass(frozen=True, slots=True)
class ModuleGate:
    """Admit only rows whose project has *module* enabled.

    Merge :meth:`params` into the query's parameters once, then use
    :meth:`sql` for every project column the query checks.
    """

    module: str

    def __post_init__(self) -> None:
        if self.module not in _KNOWN_MODULES:
            raise ValueError(f"Unknown project module: {self.module!r}")

    @classmethod
    def for_permission(cls, permission: str | Permission) -> ModuleGate:
        """The gate of the module *permission* depends on (its catalogue group's)."""
        module = permission_module(str(permission))
        if module is None:
            raise ValueError(f"Permission {permission} depends on no project module")
        return cls(module)

    @property
    def param(self) -> str:
        """The name of the bound parameter holding the ids of the projects with the module on."""
        return f"gate_{self.module}_project_ids"

    async def params(self, session: AsyncSession) -> dict[str, list[int]]:
        """The bind parameters :meth:`sql` expects: the projects with the module on, read now."""
        rows = await session.execute(select(EnabledModule.project_id).where(EnabledModule.name == self.module))
        return {self.param: sorted(set(rows.scalars()))}

    def sql(self, project_id_column: str) -> str:
        """A predicate, without a leading AND, true when the project in *project_id_column* has the module on."""
        if not _COLUMN_RE.fullmatch(project_id_column):
            raise ValueError(f"Not a column reference: {project_id_column!r}")
        return f"{project_id_column} = ANY(:{self.param})"


#: Wiki pages, and attachments on them, need the wiki module.
WIKI_GATE = ModuleGate.for_permission(Permission.VIEW_WIKI)
#: Transcripts need the meetings module, chats the conversations module.
MEETINGS_GATE = ModuleGate.for_permission(Permission.VIEW_MEETINGS)
CONVERSATIONS_GATE = ModuleGate.for_permission(Permission.VIEW_CONVERSATIONS)
