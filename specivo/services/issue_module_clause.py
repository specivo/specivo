"""The issue tracking module as a predicate over ``issues``.

Every issue read follows the module switch (``issue_read_rule``): in a project whose issue tracking
module is off no issue is read, administrators included, as for wiki pages
(``projects_granting(..., module=True)``). ``IssueService.visible_issues_clause`` already includes it;
:func:`module_visible_issues_clause` stays as the name the graph readers use.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.issue import Issue
from specivo.models.project import EnabledModule

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

ISSUE_MODULE = "issue_tracking"


def module_on_clause() -> ColumnElement[bool]:
    """The project of ``Issue`` has the issue tracking module on (an uncorrelated subquery, so any FROM works)."""
    return Issue.project_id.in_(select(EnabledModule.project_id).where(EnabledModule.name == ISSUE_MODULE))


async def module_visible_issues_clause(session: AsyncSession, user: User) -> ColumnElement[bool]:
    """``IssueService.visible_issues_clause``, which is never None: the module switch binds administrators too."""
    from specivo.services.issue_service import IssueService

    visible = await IssueService().visible_issues_clause(session, user)
    return module_on_clause() if visible is None else visible
