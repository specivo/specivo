"""Meeting links: a meeting attached to an issue or a wiki page.

Attaching and detaching need ``manage_meetings`` in the meeting's project
(the router checks it) and, in the target's project, the right to change
the target (one check for both, ``MeetingLinkService._authorize``):
``edit_issues`` for an issue, ``manage_wiki`` for a page. A target the actor
may not see answers 404 exactly like one that does not exist; a visible
target they may not change answers 403. An agent acting for a person is
checked for both projects, and the person must see the meeting and the
target (``meeting_access.guard``). A second link to the same target is 422
``link_exists``.

Each link records its provenance (who attached it, through which key, on
whose behalf). Reading lists only the targets the reader may see now; a link
to anything else is left out, uncounted.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, cast

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting, MeetingLink
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.schemas.meeting import MeetingLinkOut
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, item_type, resolve_item_ref
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.permission_service import Permission, check_module_permission
from specivo.services.provenance import stamp

LinkTargetType = Literal["issue", "wiki_page"]


def _target_not_found() -> NotFoundError:
    return NotFoundError(_("Link target not found"))


def _link_exists() -> AppError:
    return AppError(
        code="link_exists",
        message=_("The meeting is already attached to this item."),
        status_code=422,
        field="target",
    )


async def target_project(session: AsyncSession, kind: str, target_id: int) -> int:
    if kind == ISSUE:
        project_id = await session.scalar(select(Issue.project_id).where(Issue.id == target_id))
    else:
        project_id = await session.scalar(
            select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.id == target_id)
        )
    if project_id is None:
        raise _target_not_found()
    return int(project_id)


class MeetingLinkService:
    """Attach, detach and list a meeting's links; see the module docstring."""

    async def add(self, session: AsyncSession, meeting: Meeting, target: str, actor: User) -> MeetingLink:
        item = await resolve_target(session, actor, target)
        kind = item[0]
        await authorize_target(session, meeting, item, actor)
        link = MeetingLink(
            meeting_id=meeting.id,
            target_issue_id=item[1] if kind == ISSUE else None,
            target_wiki_page_id=item[1] if kind == WIKI_PAGE else None,
            **stamp(actor).columns(),
        )
        try:
            async with session.begin_nested():
                session.add(link)
                await session.flush()
        except IntegrityError as exc:
            raise _link_exists() from exc
        return link

    async def remove(self, session: AsyncSession, meeting: Meeting, link_id: int, actor: User) -> None:
        """Detach a link of *meeting*; one to a target the actor may not see is not found."""
        link = await session.get(MeetingLink, link_id)
        if link is None or link.meeting_id != meeting.id:
            raise NotFoundError(_("Link not found"))
        item = target_of(link)
        visible = await visible_items(session, actor, [item])
        if item not in visible:
            raise NotFoundError(_("Link not found"))
        await authorize_target(session, meeting, item, actor)
        await session.delete(link)
        await session.flush()

    async def list_for_reader(self, session: AsyncSession, meeting: Meeting, reader: User) -> list[MeetingLinkOut]:
        """The meeting's links whose targets *reader* may see, oldest first."""
        links = list(
            (
                await session.execute(
                    select(MeetingLink).where(MeetingLink.meeting_id == meeting.id).order_by(MeetingLink.id)
                )
            ).scalars()
        )
        if not links:
            return []
        items = {link.id: target_of(link) for link in links}
        nodes = await describe_items(session, await visible_items(session, reader, list(items.values())))
        return [
            MeetingLinkOut(
                id=link.id,
                target_type=cast("LinkTargetType", items[link.id][0]),
                target_ref=node.ref,
                target_title=node.title,
                url=node.url or "",
                origin=link.origin,
                created_at=link.created_at,
            )
            for link in links
            if (node := nodes.get(items[link.id])) is not None
        ]


class _Targeted(Protocol):
    target_issue_id: int | None
    target_wiki_page_id: int | None


async def resolve_target(session: AsyncSession, actor: User, target: str) -> tuple[str, int]:
    """The issue or page *target* names (``ACME-12``, ``wiki:ACME/slug``) if *actor* sees it; else 404 (422 bad ref)."""
    try:
        kind, target_id = await resolve_item_ref(session, actor, target.strip())
    except ValueError as exc:
        raise ValidationError(str(exc), field="target") from exc
    except (NotFoundError, PermissionDeniedError) as exc:
        raise _target_not_found() from exc
    if kind not in (ISSUE, WIKI_PAGE):
        raise _target_not_found()
    return (kind, int(target_id))


async def authorize_target(session: AsyncSession, meeting: Meeting, item: tuple[str, int], actor: User) -> None:
    """The one check of linking a meeting (or a passage of it) to *item*, and of removing the link.

    The caller has checked ``manage_meetings`` on the meeting and that the
    actor sees the target. Here: ``edit_issues`` (an issue) or
    ``manage_wiki`` (a page) in the target's project, else 403; then
    ``meeting_access.guard`` for the meeting's project and the meeting, and
    for the target's project and the target; then the actor's and the
    person's sight of the meeting once more under the meeting's row lock
    (``meeting_access.recheck_under_lock``).
    """
    kind, target_id = item
    project_id = await target_project(session, kind, target_id)
    permission = Permission.EDIT_ISSUES if kind == ISSUE else Permission.MANAGE_WIKI
    if not await check_module_permission(session, actor, project_id, permission):
        raise PermissionDeniedError(_("You may not change the item the meeting is attached to"))
    await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
    await guard(session, actor, permission, project_id, items=[item])
    # Again under the meeting's lock: the actor or the person may have lost the meeting since.
    await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)


def target_of(link: _Targeted) -> tuple[str, int]:
    """``("issue", id)`` or ``("wiki_page", id)`` of a meeting or passage link."""
    if link.target_issue_id is not None:
        return (ISSUE, link.target_issue_id)
    return (WIKI_PAGE, int(link.target_wiki_page_id or 0))


async def visible_items(session: AsyncSession, user: User, items: list[tuple[str, int]]) -> set[tuple[str, int]]:
    """The items among *items* that *user* may see."""
    from specivo.services.entity_link_reader import GraphReader

    reader = GraphReader(session, user)
    await reader.load(items)
    return {item for item in items if reader.visible(item)}


async def describe_items(session: AsyncSession, visible: set[tuple[str, int]]) -> dict[Any, Any]:
    """The display data (``LinkNode``) of the *visible* items only."""
    nodes: dict[Any, Any] = {}
    for kind in (ISSUE, WIKI_PAGE):
        ids = {item[1] for item in visible if item[0] == kind}
        if ids:
            nodes.update(await item_type(kind).describe(session, ids))
    return nodes
