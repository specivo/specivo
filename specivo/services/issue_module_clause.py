"""The issues a reader may see in the link graph and the readers on it: visible, with issue tracking on.

``IssueService.visible_issues_clause`` is the issue read rule of roles and private issues. The link graph,
glossary, decisions, context pack, who-knows and the knowledge report also follow the module switch, as they
do for wiki pages (``projects_granting(..., module=True)``): in a project whose issue tracking module is off
no issue is read through them, administrators included.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import and_, exists, select

from specivo.models.issue import Issue
from specivo.models.project import EnabledModule

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

ISSUE_MODULE = "issue_tracking"


def module_on_clause() -> ColumnElement[bool]:
    """The project of ``Issue`` (unaliased) has the issue tracking module on."""
    return exists(
        select(EnabledModule.id).where(EnabledModule.project_id == Issue.project_id, EnabledModule.name == ISSUE_MODULE)
    )


async def module_visible_issues_clause(session: AsyncSession, user: User) -> ColumnElement[bool]:
    """``IssueService.visible_issues_clause`` narrowed to projects with issue tracking on; never None."""
    from specivo.services.issue_service import IssueService

    visible = await IssueService().visible_issues_clause(session, user)
    module_on = module_on_clause()
    return module_on if visible is None else and_(visible, module_on)
