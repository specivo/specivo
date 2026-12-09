"""The subject types of the built-in knowledge health rules: issues, wiki pages and decisions.

Each says which dismissal column holds it, which permission dismisses a
finding about it (``edit_issues``, ``manage_wiki``, ``manage_decisions``,
as the design of the report lists them), how a ref names it within one
project, and whether a reader may see it. A ref that names an item of
another project, or none, finds nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_, select

from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.entity_link_refs import RefError
from specivo.services.entity_link_types import DECISION, ISSUE, WIKI_PAGE, parse_item_ref
from specivo.services.knowledge_health import SubjectType, register_subject_type
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.services.entity_link_refs import ItemRef
    from specivo.services.knowledge_health_access import ReaderAccess


def _ref_in(project: Project, ref: str, item_type: str) -> ItemRef | None:
    """*ref* parsed, if it names an item of *item_type* in *project* (by its current key)."""
    try:
        parsed = parse_item_ref(ref.strip())
    except RefError:
        return None
    if parsed.type != item_type or parsed.anchor is not None or parsed.project_key != project.key.upper():
        return None
    return parsed


def page_in(project_id: int) -> ColumnElement[bool]:
    """The pages (``WikiPage``) of a project's wiki that are not in the trash."""
    return and_(
        WikiPage.wiki_id.in_(select(Wiki.id).where(Wiki.project_id == project_id).scalar_subquery()),
        WikiPage.deleted_at.is_(None),
    )


async def _find_issue(session: AsyncSession, project: Project, ref: str) -> int | None:
    parsed = _ref_in(project, ref, ISSUE)
    if parsed is None:
        return None
    return await session.scalar(
        select(Issue.id).where(Issue.project_id == project.id, Issue.sequence_number == int(parsed.key))
    )


async def _issue_visible(session: AsyncSession, access: ReaderAccess, issue_id: int) -> bool:
    if not access.issues:
        return False
    found = await session.scalar(
        select(Issue.id).where(Issue.id == issue_id, Issue.project_id == access.project.id, access.visible_issue())
    )
    return found is not None


async def _find_page(session: AsyncSession, project: Project, ref: str) -> int | None:
    parsed = _ref_in(project, ref, WIKI_PAGE)
    if parsed is None:
        return None
    return await session.scalar(select(WikiPage.id).where(page_in(project.id), WikiPage.slug == str(parsed.key)))


async def _page_visible(session: AsyncSession, access: ReaderAccess, page_id: int) -> bool:
    if not access.wiki:
        return False
    found = await session.scalar(select(WikiPage.id).where(WikiPage.id == page_id, page_in(access.project.id)))
    return found is not None


async def _find_decision(session: AsyncSession, project: Project, ref: str) -> int | None:
    parsed = _ref_in(project, ref, DECISION)
    if parsed is None:
        return None
    return await session.scalar(
        select(Decision.id).where(Decision.project_id == project.id, Decision.number == int(parsed.key))
    )


async def _decision_visible(session: AsyncSession, access: ReaderAccess, decision_id: int) -> bool:
    if not access.decisions:
        return False
    found = await session.scalar(
        select(Decision.id).where(Decision.id == decision_id, Decision.project_id == access.project.id)
    )
    return found is not None


register_subject_type(
    SubjectType(ISSUE, "subject_issue_id", Permission.EDIT_ISSUES, find=_find_issue, visible=_issue_visible)
)
register_subject_type(
    SubjectType(WIKI_PAGE, "subject_wiki_page_id", Permission.MANAGE_WIKI, find=_find_page, visible=_page_visible)
)
register_subject_type(
    SubjectType(
        DECISION,
        "subject_decision_id",
        Permission.MANAGE_DECISIONS,
        find=_find_decision,
        visible=_decision_visible,
        item_scoped=False,  # decisions have no visibility of their own: the project's is theirs
    )
)
