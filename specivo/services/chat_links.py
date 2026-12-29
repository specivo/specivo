"""Links from messages of a chat to issues and wiki pages.

As passage links of a meeting (:mod:`specivo.services.passage_link_service`),
with the chat's rules: linking and removing a link need
``manage_conversations`` on the chat (the route checks it) and the right to
change the target (``edit_issues``, ``manage_wiki``; 403, 404 for one the
caller may not see), for an agent also of its person. A link names whole
messages (``conversations.chat_excerpts``): one, or a range by time in one
thread. The same messages are linked to one target once (422
``link_exists``).

A request follows the links of its messages (:func:`settle`). Everything is
done under the chat's row lock.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.passage_link import LINK_DISCUSSED, PassageLink
from specivo.schemas.chat_request import ChatLinkOut
from specivo.services import quote_copies
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE
from specivo.services.meeting_access import guard
from specivo.services.meeting_link_service import (
    describe_items,
    resolve_target,
    target_of,
    target_permission,
    target_project,
    visible_items,
)
from specivo.services.permission_service import check_module_permission
from specivo.services.provenance import stamp

if TYPE_CHECKING:
    from sqlalchemy.engine import CursorResult
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

type Item = tuple[str, int]


async def link(
    session: AsyncSession, chat: conversations.Conversation, number: int, target: str, last: int | None, actor: User
) -> PassageLink:
    """Link message *number*, or the range up to *last*, to *target*."""
    item = await resolve_target(session, actor, target)
    await _authorize(session, chat, item, actor)
    return await _link(session, chat, item, (number, last), actor)


async def link_request(
    session: AsyncSession,
    chat: conversations.Conversation,
    request_id: int,
    lock_version: int,
    target: str,
    actor: User,
) -> PassageLink:
    """Link the first message of a request to the issue *target*, which settles it; 409 when it changed meanwhile."""
    item = await resolve_target(session, actor, target)
    if item[0] != ISSUE:
        raise ValidationError(_("A request can only be linked to an issue"), field="target")
    await _authorize(session, chat, item, actor)
    request = await conversations.chat_requests.to_link(session, chat, request_id, lock_version)
    return await _link(session, chat, item, (request.first_number, None), actor)


async def _link(
    session: AsyncSession, chat: conversations.Conversation, item: Item, span: tuple[int, int | None], actor: User
) -> PassageLink:
    """Under the chat's lock, once everything was checked."""
    messages = await conversations.chat_excerpts.message_range(session, chat, *span)
    numbers = [m.number for m in messages]
    if await _is_linked(session, chat, item, numbers):
        raise AppError(
            code="link_exists",
            message=_("These messages are already linked to this item."),
            status_code=422,
            field="target",
        )
    made = await add(session, chat, messages, LINK_DISCUSSED, item, actor)
    await settle(session, chat, numbers, actor)
    return made


async def unlink(session: AsyncSession, chat: conversations.Conversation, link_id: int, actor: User) -> None:
    """Remove a link of the chat; 404 for one whose target the actor may not see, like for a missing one."""
    row = await _own_link(session, chat, link_id)
    item = target_of(row) if row is not None else (ISSUE, 0)
    if item not in await visible_items(session, actor, [item]) or row is None:
        raise _link_not_found()
    await _authorize(session, chat, item, actor)
    row = await _own_link(session, chat, link_id)
    if row is None:  # removed while this waited for the lock
        raise _link_not_found()
    numbers = (await _numbers(session, [row.excerpt_id])).get(row.excerpt_id, [])
    excerpt_id = row.excerpt_id
    await session.delete(row)
    await session.flush()
    if await session.scalar(select(PassageLink.id).where(PassageLink.excerpt_id == excerpt_id).limit(1)) is None:
        await conversations.delete_excerpts(session, [excerpt_id])
    await settle(session, chat, numbers, actor)


async def add(
    session: AsyncSession,
    chat: conversations.Conversation,
    messages: Collection[conversations.chat_excerpts.ChatMessage],
    link_type: str,
    item: Item,
    actor: User,
) -> PassageLink:
    """The link and its excerpt; the caller checked everything and holds the chat's lock."""
    made_by = stamp(actor).columns()
    excerpt = await conversations.chat_excerpts.create(session, chat, list(messages), made_by)
    kind, target_id = item
    row = PassageLink(
        conversation_id=chat.id,
        excerpt_id=excerpt.id,
        link_type=link_type,
        target_issue_id=target_id if kind == ISSUE else None,
        target_wiki_page_id=target_id if kind == WIKI_PAGE else None,
        **made_by,
    )
    session.add(row)
    await session.flush()
    return row


async def settle(
    session: AsyncSession, chat: conversations.Conversation, numbers: Collection[int], actor: User | None
) -> None:
    """The requests of messages *numbers* follow the links there are: after a link changed, and after a request
    was marked or reopened, as links made before that count too."""
    rows = [row for row in await _links(session, chat) if row.target_issue_id is not None and row.rejected_at is None]
    covered = await _numbers(session, [row.excerpt_id for row in rows])
    linked: dict[int, set[int]] = {}
    for row in rows:
        linked.setdefault(cast("int", row.target_issue_id), set()).update(covered.get(row.excerpt_id, ()))
    await conversations.chat_requests.follow_links(session, chat, numbers, linked, actor)


async def list_for_reader(session: AsyncSession, chat: conversations.Conversation, reader: User) -> list[ChatLinkOut]:
    """The links of the chat whose targets *reader*, who may open the chat, may see, oldest first."""
    return await links_out(session, await _links(session, chat), reader)


async def list_for_messages(
    session: AsyncSession, chat: conversations.Conversation, numbers: Collection[int], reader: User
) -> dict[int, list[ChatLinkOut]]:
    """Those links of messages *numbers*, by the message's number: what a page of the chat shows."""
    excerpts = await conversations.excerpts_of_passages(session, chat.id, numbers)
    if not excerpts:
        return {}
    rows = await session.scalars(
        select(PassageLink)
        .where(PassageLink.conversation_id == chat.id, PassageLink.excerpt_id.in_(sorted(excerpts)))
        .order_by(PassageLink.id)
    )
    found: dict[int, list[ChatLinkOut]] = {}
    for link in await links_out(session, list(rows), reader):
        for number in set(link.numbers).intersection(numbers):
            found.setdefault(number, []).append(link)
    return found


async def links_out(session: AsyncSession, links: Collection[PassageLink], reader: User) -> list[ChatLinkOut]:
    items = {row.id: target_of(row) for row in links}
    nodes = await describe_items(session, await visible_items(session, reader, list(items.values())))
    shown = [row for row in links if row.rejected_at is None and items[row.id] in nodes]
    numbers = await _numbers(session, [row.excerpt_id for row in shown])
    return [
        ChatLinkOut(
            id=row.id,
            numbers=numbers.get(row.excerpt_id, []),
            link_type=cast("Any", row.link_type),
            target_type=cast("Any", items[row.id][0]),
            target_ref=nodes[items[row.id]].ref,
            target_title=nodes[items[row.id]].title,
            url=nodes[items[row.id]].url or "",
            origin=row.origin,
            created_at=row.created_at,
        )
        for row in shown
    ]


async def forget_issue(session: AsyncSession, issue_id: int, actor: User | None) -> None:
    """The issue is about to be deleted: its links from chats go, and their requests follow what is left."""
    await _forget_links(session, PassageLink.target_issue_id == issue_id, actor)


async def forget_purged_links(session: AsyncSession, link_ids: list[int]) -> int:
    """Remove a bounded set of links, settling requests in any chat that lost one."""
    return await _forget_links(session, PassageLink.id.in_(link_ids), None, include_other=True)


async def _forget_links(
    session: AsyncSession, predicate: ColumnElement[bool], actor: User | None, *, include_other: bool = False
) -> int:
    linked = select(PassageLink.conversation_id).where(predicate).distinct().order_by(PassageLink.conversation_id)
    removed = 0
    for conversation_id in await session.scalars(linked):
        try:
            chat = await conversations.get(session, conversation_id)
            if chat.kind != conversations.KIND_CHAT:
                continue
            chat = await conversations.lock(session, chat)
        except NotFoundError:
            # The conversation and its links may have been deleted while waiting.
            continue
        removed += await _forget_chat_links(session, chat, predicate, actor)
    if include_other:
        # A meeting link never affects a request.
        result = await session.execute(delete(PassageLink).where(predicate))
        removed += cast("CursorResult", result).rowcount
    return removed


async def _forget_chat_links(
    session: AsyncSession, chat: conversations.Conversation, predicate: ColumnElement[bool], actor: User | None
) -> int:
    rows = list(await session.scalars(select(PassageLink).where(PassageLink.conversation_id == chat.id, predicate)))
    if not rows:
        return 0
    numbers = await _numbers(session, [row.excerpt_id for row in rows])
    await session.execute(delete(PassageLink).where(PassageLink.id.in_([row.id for row in rows])))
    await settle(session, chat, {n for of_link in numbers.values() for n in of_link}, actor)
    return len(rows)


async def forget_chat(session: AsyncSession, conversation_id: int) -> None:
    """The chat is deleted: its links go, and the records of the words copied from it."""
    await session.execute(
        delete(PassageLink)
        .where(PassageLink.conversation_id == conversation_id)
        .execution_options(synchronize_session=False)
    )
    await quote_copies.delete_for_conversations(session, [conversation_id])


async def _authorize(session: AsyncSession, chat: conversations.Conversation, item: Item, actor: User) -> None:
    """Both sides of a link, for *actor* and an agent's person; then the chat's lock, and both again."""
    await _may_change_target(session, item, actor)
    await conversations.policy_for(chat.kind).begin_write(session, chat, actor)
    await _may_change_target(session, item, actor)


async def _may_change_target(session: AsyncSession, item: Item, actor: User) -> None:
    kind, target_id = item
    project_id = await target_project(session, kind, target_id)
    permission = target_permission(kind)
    if not await check_module_permission(session, actor, project_id, permission):
        raise PermissionDeniedError(_("You may not change the item the messages are linked to"))
    await guard(session, actor, permission, project_id, items=[item])


async def _links(session: AsyncSession, chat: conversations.Conversation) -> list[PassageLink]:
    rows = await session.scalars(
        select(PassageLink)
        .where(PassageLink.conversation_id == chat.id)
        .order_by(PassageLink.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _own_link(session: AsyncSession, chat: conversations.Conversation, link_id: int) -> PassageLink | None:
    return await session.scalar(
        select(PassageLink)
        .where(PassageLink.id == link_id, PassageLink.conversation_id == chat.id)
        .execution_options(populate_existing=True)
    )


async def _is_linked(session: AsyncSession, chat: conversations.Conversation, item: Item, numbers: list[int]) -> bool:
    same = [
        row.excerpt_id
        for row in await _links(session, chat)
        if row.link_type == LINK_DISCUSSED and target_of(row) == item
    ]
    return numbers in (await _numbers(session, same)).values()


async def _numbers(session: AsyncSession, excerpt_ids: Collection[int]) -> dict[int, list[int]]:
    """The messages of each excerpt, by time when it was made."""
    found = await conversations.excerpts_by_ids(session, excerpt_ids)
    return {excerpt_id: [part.number for part in excerpt.parts] for excerpt_id, excerpt in found.items()}


def _link_not_found() -> NotFoundError:
    return NotFoundError(_("Link not found"))


conversations.register_deleted(forget_chat)
