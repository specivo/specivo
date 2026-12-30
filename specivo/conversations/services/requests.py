"""What people do with requests: mark a message, assign, dismiss, reopen, and give one an issue.

The caller (a route) has checked that the actor may open the chat (404) and
holds the permission (403). Every write here takes the chat's steps (the "on
behalf of" guard, the row lock with the rule checked again under it), so
requests, messages and links of one chat change one after the other. A write
on a request somebody changed since it was read is refused (409).

- **mark**: one message becomes a request that waits from now on, whatever
  the project's rule says and whoever wrote it, but not a bot. A message that
  is in an open request already gives that one; one in a request that is over
  is 409: reopen it.
- **assign**: somebody who may open the chat (422 for anybody else, whatever
  the cause). They are told, unless they did it themselves.
- **dismiss**: an open or answered one. **reopen**: an answered or dismissed
  one; it waits from now on, and its assignee is told again. One with an issue is neither until the link goes.
- **Links** (:func:`follow_links`): a link from a message to an issue makes
  its request ``linked``; without one it is answered if it was, else open.

Audited: dismissed, reopened, an issue made (ids only). A link and an
assignment are shown on the request itself. Readers get
``conversation.updated`` with the changed field ``requests``.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NoReturn

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.excerpt import STAMP_COLUMNS
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.request import ANSWERED, DISMISSED, LINKED, OPEN, Request
from specivo.conversations.policy import (
    EVENT_REQUEST_DISMISSED,
    EVENT_REQUEST_ISSUE_CREATED,
    EVENT_REQUEST_REOPENED,
    policy_for,
)
from specivo.conversations.services import file_messages, request_bursts, request_reminders, request_tracking
from specivo.conversations.services.request_bursts import Message
from specivo.core.exceptions import ConflictError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User


def request_not_found() -> NotFoundError:
    """The one 404 of a request that is missing or in a chat the reader may not open."""
    return NotFoundError(_("Request not found"))


async def chat_number_of(session: AsyncSession, project_id: int, request_id: int) -> int | None:
    """The number of the project's chat with this request; says nothing about who may open it."""
    return await session.scalar(
        select(Conversation.number)
        .join(Request, Request.conversation_id == Conversation.id)
        .where(Request.id == request_id, Conversation.project_id == project_id)
    )


async def get(session: AsyncSession, chat: Conversation, request_id: int, lock_version: int | None = None) -> Request:
    """The request as it is under the chat's lock; 409 when it is not at *lock_version*."""
    request = await session.scalar(
        select(Request)
        .where(Request.id == request_id, Request.conversation_id == chat.id)
        .execution_options(populate_existing=True)
    )
    if request is None:
        raise request_not_found()
    if lock_version is not None and request.lock_version != lock_version:
        raise ConflictError(_("The request was changed by someone else; reload it and try again"))
    return request


async def mark(
    session: AsyncSession,
    conversation: Conversation,
    number: int,
    stamp: Mapping[str, Any],
    actor: User,
    lock_version: int | None = None,
) -> Request:
    """Make message *number* a request; *stamp*: core's provenance columns. 409 when it is not at *lock_version*."""
    chat = await begin(session, conversation, actor)
    if lock_version is not None:
        await _check_message(session, chat, number, lock_version)
    clients, staff = await request_tracking.said(session, chat, Passage.number == number, of_files=True)
    if not clients and not staff:
        await _refuse_message(session, chat, number)
    [message] = clients or staff
    found = await request_tracking.covering(session, chat, [message])
    waiting = next((r for r in found if r.status == OPEN), None)
    if waiting is None and found:
        raise ConflictError(_("This message belongs to a request that is not open any more"))
    marked = await file_messages.mark(session, chat, number)
    if waiting is not None:
        if marked:  # it was in the time of the request, but did not count
            await done(session, chat, actor)
        return waiting
    request = await _open(session, chat, message, stamp)
    await done(session, chat, actor)
    return request


async def _check_message(session: AsyncSession, chat: Conversation, number: int, lock_version: int) -> None:
    """409 when the message was edited or hidden since it was read; a missing one is refused as any other."""
    now = await session.scalar(
        select(Passage.lock_version).where(
            Passage.kind == chat.kind, Passage.conversation_id == chat.id, Passage.number == number
        )
    )
    if now is not None and now != lock_version:
        raise ConflictError(_("A message was changed since you read it; read it again and try again"))


async def _open(session: AsyncSession, chat: Conversation, message: Message, stamp: Mapping[str, Any]) -> Request:
    rules = await request_tracking.rules_of(session, chat.project_id)
    request = request_bursts.open_from(message, rules, waiting_since=datetime.now(UTC))
    request.conversation_id, request.project_id = chat.id, chat.project_id
    for name in STAMP_COLUMNS:
        setattr(request, name, stamp[name])
    session.add(request)
    return request


async def open_suggested(
    session: AsyncSession, chat: Conversation, messages: Sequence[Message], stamp: Mapping[str, Any]
) -> Request:
    """One request of the clients' *messages* (of one thread, by time, in no request yet), waiting from now on.

    Under the chat's lock; *stamp*: the provenance of who suggested it. The caller calls :func:`done`.
    """
    request = await _open(session, chat, messages[0], stamp)
    request.last_number, request.last_at = messages[-1].number, messages[-1].occurred_at
    await session.flush()
    return request


async def assign(
    session: AsyncSession,
    conversation: Conversation,
    request_id: int,
    assignee_id: int | None,
    lock_version: int,
    actor: User,
) -> Request:
    if assignee_id is not None:
        # The user first, then the conversation: the order a user's delete takes.
        await ports.people().lock_users(session, {assignee_id})
    chat = await begin(session, conversation, actor)
    request = await get(session, chat, request_id, lock_version)
    if assignee_id is not None:
        usable = await ports.people().usable_ids(session, actor, {assignee_id})
        if not usable & await access.reader_ids(session, chat):
            raise ValidationError(_("The assignee must be able to open the conversation"), field="assignee_id")
    if assignee_id == request.assignee_id:  # only now: a hidden assignee is no different from anybody else
        return request
    request.assignee_id = assignee_id
    await request_reminders.assigned(session, chat, request, actor.id)
    await done(session, chat, actor)
    return request


async def dismiss(
    session: AsyncSession,
    conversation: Conversation,
    request_id: int,
    reason: str | None,
    lock_version: int,
    actor: User,
) -> Request:
    chat = await begin(session, conversation, actor)
    request = await get(session, chat, request_id, lock_version)
    await dismiss_locked(session, chat, request, reason, actor)
    await done(session, chat, actor)
    return request


async def dismiss_locked(
    session: AsyncSession, chat: Conversation, request: Request, reason: str | None, actor: User
) -> None:
    """:func:`dismiss` under the chat's lock; the caller calls :func:`done`."""
    if request.status not in (OPEN, ANSWERED):
        raise _wrong_state(request)
    request_bursts.dismiss(request, reason, actor.id)
    await request_reminders.settle(session, [request])
    await audit(session, chat, actor, EVENT_REQUEST_DISMISSED, request)


async def reopen(
    session: AsyncSession, conversation: Conversation, request_id: int, lock_version: int, actor: User
) -> Request:
    # Told again below: their account before the conversation, as in :func:`assign`.
    assignee_id = await session.scalar(select(Request.assignee_id).where(Request.id == request_id))
    if assignee_id is not None:
        await ports.people().lock_users(session, {assignee_id})
    chat = await begin(session, conversation, actor)
    request = await get(session, chat, request_id, lock_version)
    if request.status not in (ANSWERED, DISMISSED):
        raise _wrong_state(request)
    if not await request_tracking.messages_of(session, chat, request):
        raise ConflictError(_("The messages of this request were deleted"))
    request_bursts.reopen(request, datetime.now(UTC), await request_tracking.rules_of(session, chat.project_id))
    await request_reminders.settle(session, [request])
    now = request.assignee_id
    # Assigned to somebody else at this very moment: their account only if it is free, as the chat is locked by now.
    if now == assignee_id or (now and await ports.people().lock_users(session, {now}, wait=False)):
        await request_reminders.tell_assignee(session, chat, request, actor.id)
    await audit(session, chat, actor, EVENT_REQUEST_REOPENED, request)
    await done(session, chat, actor)
    return request


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


async def to_link(session: AsyncSession, chat: Conversation, request_id: int, lock_version: int) -> Request:
    """The request an issue is about to be linked to, under the chat's lock; 409 when it changed or was dismissed.

    A dismissed one would stay dismissed, link or not.
    """
    request = await get(session, chat, request_id, lock_version)
    if request.status == DISMISSED:
        raise _wrong_state(request)
    return request


async def begin_issue(
    session: AsyncSession,
    conversation: Conversation,
    request_id: int,
    actor: User,
    lock_version: int | None = None,
) -> tuple[Conversation, Request, list[int]]:
    """Before an issue is made from a request: the chat locked, the request, and the numbers of its messages.

    Who may open the chat may do this (404 for anybody else); 409 when the request is not at *lock_version*, has
    an issue, was dismissed, or has no message left.
    """
    await access.guard(session, actor, access.VIEW, conversation.project_id, conversation=conversation)
    chat = await access.recheck_under_lock(session, actor, access.VIEW, conversation)
    request = await get(session, chat, request_id, lock_version)
    if request.status not in (OPEN, ANSWERED):
        raise _wrong_state(request)
    messages = await request_tracking.messages_of(session, chat, request)
    if not messages:
        raise ConflictError(_("The messages of this request were deleted"))
    return chat, request, [m.number for m in messages]


async def check_messages(session: AsyncSession, chat: Conversation, request: Request, numbers: Collection[int]) -> None:
    """409 unless messages *numbers* are all in *request*: written in its time and thread, by staff too, and there."""
    clients, staff = await request_tracking.said(session, chat, Passage.number.in_(numbers))
    if {m.number for m in (*clients, *staff) if request_bursts.covers(request, m)} != set(numbers):
        raise ConflictError(_("Some of these messages are not in the request any more; reload it and try again"))


async def finish_issue(session: AsyncSession, chat: Conversation, request: Request, issue_id: int, actor: User) -> None:
    """Issue *issue_id* was made from *request*, in the transaction :func:`begin_issue` began."""
    request_bursts.link(request, issue_id)
    await request_reminders.settle(session, [request])
    await audit(session, chat, actor, EVENT_REQUEST_ISSUE_CREATED, request, issue_id=issue_id)
    await done(session, chat, actor)


async def follow_links(
    session: AsyncSession,
    chat: Conversation,
    numbers: Collection[int],
    linked: Mapping[int, Collection[int]],
    actor: User | None,
) -> None:
    """Make the requests of messages *numbers* follow the links there are. *linked*: each issue linked in the
    chat now, the oldest link first, and from which messages.

    The first issue counts while it is linked, also from a deleted message. A dismissed request stays
    dismissed. Under the chat's lock. *actor* None: nobody is known, and open pages are not told.
    """
    wanted = {*numbers, *(n for of_issue in linked.values() for n in of_issue)}
    clients, staff = await request_tracking.said(session, chat, Passage.number.in_(wanted), with_deleted=True)
    messages = {m.number: m for m in (*clients, *staff)}
    changed = False
    requests = await request_tracking.covering(session, chat, [m for n, m in messages.items() if n in numbers])
    for request in requests:
        issues = [
            issue_id
            for issue_id, of_issue in linked.items()
            if any(n in messages and request_bursts.covers(request, messages[n]) for n in of_issue)
        ]
        changed = await _follow(session, chat, request, issues) or changed
    await request_reminders.settle(session, requests)
    if changed and actor is not None:
        await done(session, chat, actor)


async def _follow(session: AsyncSession, chat: Conversation, request: Request, issues: list[int]) -> bool:
    if request.status == DISMISSED or request.issue_id in issues:
        return False
    if issues:
        request_bursts.link(request, issues[0])
        return True
    if request.status != LINKED:
        return False
    rules = await request_tracking.rules_of(session, chat.project_id)
    request_bursts.unlink(request, datetime.now(UTC), rules)
    # Messages deleted while it had an issue leave it now.
    await request_tracking.drop_deleted(session, chat, request, rules)
    return True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def begin(session: AsyncSession, conversation: Conversation, actor: User) -> Conversation:
    """The chat locked, once *actor*, and an agent's person, may still manage it (404, 403)."""
    await access.guard(session, actor, access.MANAGE, conversation.project_id, conversation=conversation)
    return await access.recheck_under_lock(session, actor, access.MANAGE, conversation)


async def _refuse_message(session: AsyncSession, chat: Conversation, number: int) -> NoReturn:
    known = await session.scalar(
        select(Passage.number).where(
            Passage.kind == chat.kind, Passage.conversation_id == chat.id, Passage.number == number
        )
    )
    if known is None:
        raise NotFoundError(_("The conversation has no message with this number"))
    raise ValidationError(_("Only a message a person wrote, and that is not deleted, can be a request"), field="number")


def _wrong_state(request: Request) -> ConflictError:
    messages = {
        OPEN: _("The request is open"),
        LINKED: _("The request has an issue; remove the link first"),
        DISMISSED: _("The request was dismissed; reopen it first"),
    }
    return ConflictError(messages[request.status])


async def audit(
    session: AsyncSession, chat: Conversation, actor: User, event: str, request: Request, **details: Any
) -> None:
    await ports.journal().audit(session, chat, actor, event, {"request_id": request.id, **details})


async def done(session: AsyncSession, chat: Conversation, actor: User) -> None:
    """After a change: open pages are told that the chat's requests changed."""
    await session.flush()
    policy = policy_for(chat.kind)
    await policy.announce(session, await policy.owner(session, chat), actor, ["requests"])
