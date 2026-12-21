"""The written item an evidence trail is asked for: an issue, a history entry or comment, a wiki version, a decision.

:func:`resolve` turns a ref into a :class:`TrailWrite` the reader may see, or
the same 404 as a ref that names nothing: ``ACME-12`` (the issue's creation),
``ACME-12#3`` (its history entry or comment 3), ``wiki:ACME/slug`` with a
version number (that version; the newest without one), ``decision:ACME/4``
(the decision's creation). Each is read with the rule of its own pages: issue
visibility and the private notes rule, ``view_wiki`` with the wiki module on,
the decision log's read rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select, union_all

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.wiki import WikiContent
from specivo.services.entity_link_refs import ANCHOR_COMMENT, RefError
from specivo.services.entity_link_types import DECISION, ISSUE, WIKI_PAGE, parse_item_ref

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.services.entity_link_refs import ItemRef

#: The item kinds a write names, as the trail matches them against audit rows.
ITEM_ISSUE = "issue"
ITEM_WIKI_PAGE = "wiki_page"
ITEM_DECISION = "decision"


@dataclass(frozen=True, slots=True)
class TrailWrite:
    """One written row and what its trail needs.

    ``item`` is what the write changed (``(kind, id)``); ``number`` is the
    wiki version or the decision number. ``agent_session_id`` is None for a write made in no agent session.
    """

    ref: str
    project_id: int
    project_key: str
    item: tuple[str, int]
    at: datetime
    author_id: int | None
    on_behalf_of_id: int | None
    agent_session_id: int | None
    number: int | None = None


def _not_found(ref: str) -> NotFoundError:
    return NotFoundError(f"No written item '{ref[:80]}' found")


async def resolve(session: AsyncSession, reader: User, ref: str, version: int | None = None) -> TrailWrite:
    """The write *ref* names (with *version* for a wiki page), if *reader* may read it; else 404."""
    text = (ref or "").strip()
    try:
        parsed = parse_item_ref(text)
    except RefError as exc:
        raise ValidationError(str(exc), field="ref") from None
    resolver = _RESOLVERS.get(parsed.type)
    if resolver is None or parsed.project_key is None:
        raise ValidationError("ref must name an issue, a comment, a wiki page or a decision", field="ref")
    if version is not None and parsed.type != WIKI_PAGE:
        raise ValidationError("version is only for a wiki page", field="version")
    return await resolver(session, reader, parsed, version, text)


async def _issue_write(
    session: AsyncSession, reader: User, parsed: ItemRef, _version: int | None, text: str
) -> TrailWrite:
    from specivo.services.issue_service import IssueService
    from specivo.services.journal_service import JournalService

    issue = await IssueService().get_by_display_key(session, f"{parsed.project_key}-{parsed.key}", reader)
    if parsed.anchor is None:
        return TrailWrite(
            ref=issue.display_key,
            project_id=issue.project_id,
            project_key=issue.project_key,
            item=(ITEM_ISSUE, issue.id),
            at=issue.created_at,
            author_id=issue.author_id,
            on_behalf_of_id=issue.on_behalf_of_id,
            agent_session_id=issue.agent_session_id,
        )
    if parsed.anchor.kind != ANCHOR_COMMENT:
        raise _not_found(text)
    journal = await session.scalar(
        select(Journal).where(
            Journal.issue_id == issue.id,
            Journal.sequence == parsed.anchor.number,
            await JournalService().readable_clause(session, reader, issue.project_id),
        )
    )
    if journal is None:
        raise _not_found(text)
    return TrailWrite(
        ref=f"{issue.display_key}#{journal.sequence}",
        project_id=issue.project_id,
        project_key=issue.project_key,
        item=(ITEM_ISSUE, issue.id),
        at=journal.created_at,
        author_id=journal.user_id,
        on_behalf_of_id=journal.on_behalf_of_id,
        agent_session_id=journal.agent_session_id,
    )


async def _wiki_write(
    session: AsyncSession, reader: User, parsed: ItemRef, version: int | None, text: str
) -> TrailWrite:
    from specivo.services.permission_service import Permission, check_module_permission
    from specivo.services.project_service import ProjectService
    from specivo.services.wiki_service import WikiService

    if parsed.anchor is not None:
        raise _not_found(text)
    try:
        project = await ProjectService().get_readable_by_key(session, str(parsed.project_key), reader)
    except NotFoundError:
        raise _not_found(text) from None
    if not await check_module_permission(session, reader, project.id, Permission.VIEW_WIKI):
        raise _not_found(text)
    wiki = WikiService()
    try:
        page, content = await wiki.get_page(session, project.id, str(parsed.key))
    except NotFoundError:
        raise _not_found(text) from None
    if version is not None and version != content.version:
        found = await session.scalar(
            select(WikiContent).where(WikiContent.page_id == page.id, WikiContent.version == version)
        )
        if found is None:
            raise _not_found(text)
        content = found
    return TrailWrite(
        ref=f"wiki:{project.key}/{page.slug}",
        project_id=project.id,
        project_key=project.key,
        item=(ITEM_WIKI_PAGE, page.id),
        at=content.created_at,
        author_id=content.author_id,
        on_behalf_of_id=content.on_behalf_of_id,
        agent_session_id=content.agent_session_id,
        number=content.version,
    )


async def _decision_write(
    session: AsyncSession, reader: User, parsed: ItemRef, _version: int | None, text: str
) -> TrailWrite:
    from specivo.services import decision_access
    from specivo.services.decision_service import DecisionService

    if parsed.anchor is not None:
        raise _not_found(text)
    project = await decision_access.project_for_reader(session, reader, str(parsed.project_key))
    try:
        decision = await DecisionService().get(session, project, int(parsed.key))
    except NotFoundError:
        raise _not_found(text) from None
    return TrailWrite(
        ref=f"decision:{project.key}/{decision.number}",
        project_id=project.id,
        project_key=project.key,
        item=(ITEM_DECISION, decision.id),
        at=decision.created_at,
        author_id=decision.created_by_id,
        on_behalf_of_id=decision.created_on_behalf_of_id,
        agent_session_id=decision.created_agent_session_id,
        number=decision.number,
    )


async def previous_write_at(session: AsyncSession, write: TrailWrite) -> datetime | None:
    """When the write's session last wrote the same item before *write*: where its trail starts.

    Read from the written rows (the issue's creation and history entries, the
    page's versions), so a call that only names the item (setting the session's
    issue, a timer, a trail lookup) never cuts the trail. A decision is written
    once: no earlier write.
    """
    kind, item_id = write.item
    session_id = write.agent_session_id
    if session_id is None or kind == ITEM_DECISION:
        return None
    if kind == ITEM_WIKI_PAGE:
        query = select(func.max(WikiContent.created_at)).where(
            WikiContent.page_id == item_id,
            WikiContent.agent_session_id == session_id,
            WikiContent.created_at < write.at,
        )
        return await session.scalar(query)
    times = union_all(
        select(Journal.created_at.label("at")).where(
            Journal.issue_id == item_id, Journal.agent_session_id == session_id, Journal.created_at < write.at
        ),
        select(Issue.created_at.label("at")).where(
            Issue.id == item_id, Issue.agent_session_id == session_id, Issue.created_at < write.at
        ),
    ).subquery()
    latest: datetime | None = await session.scalar(select(func.max(times.c.at)))
    return latest


_RESOLVERS: dict[str, Callable[[AsyncSession, User, ItemRef, int | None, str], Awaitable[TrailWrite]]] = {
    ISSUE: _issue_write,
    WIKI_PAGE: _wiki_write,
    DECISION: _decision_write,
}


__all__ = ["ITEM_DECISION", "ITEM_ISSUE", "ITEM_WIKI_PAGE", "TrailWrite", "previous_write_at", "resolve"]
