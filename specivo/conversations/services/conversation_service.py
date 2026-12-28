"""The conversation container: create, read, lock, delete, purge, and keep its members.

Core reaches this through :mod:`specivo.conversations.api`. Nothing here
checks who may do what: the owner of the conversation (a meeting) has
already decided that, in the same transaction.

- :func:`create` makes a conversation with a given number (a meeting's
  conversation takes the meeting's number) or the next one of its project and
  kind (``project_counters``, for kinds without a core row).
- :func:`lock` takes the conversation's row lock and reloads it: every writer
  of its passages holds it, after the owner's row lock.
- :func:`delete` and :func:`purge_project` remove conversations; everything
  in ``conv`` that belongs to them goes by cascade inside the schema.
- :func:`replace_members` makes the members with one origin exactly the
  given set (an idempotent full replace) and sets ``access``.
- :func:`shift_passage_times` moves the passages' ``occurred_at`` when the
  owner's time moves (a meeting rescheduled).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import timedelta
from typing import cast

from sqlalchemy import CursorResult, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from specivo.conversations import ports
from specivo.conversations.models.conversation import (
    ACCESS_PROJECT,
    SCHEMA,
    Conversation,
    ConversationMember,
    ProjectCounter,
)
from specivo.conversations.models.identity import IdentityMemory
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.source import ConnectCode
from specivo.conversations.services import index
from specivo.core.delete_batches import Batch, Cascade
from specivo.core.exceptions import NotFoundError


async def _next_number(session: AsyncSession, project_id: int, kind: str) -> int:
    stmt = (
        pg_insert(ProjectCounter)
        .values(project_id=project_id, kind=kind, last_number=1)
        .on_conflict_do_update(
            index_elements=[ProjectCounter.project_id, ProjectCounter.kind],
            set_={"last_number": ProjectCounter.last_number + 1},
        )
        .returning(ProjectCounter.last_number)
    )
    return int(await session.scalar(stmt) or 0)


async def create(
    session: AsyncSession,
    *,
    kind: str,
    project_id: int,
    number: int | None = None,
    author_id: int | None = None,
    access: str = ACCESS_PROJECT,
    title: str | None = None,
) -> Conversation:
    """A new conversation of *kind* in *project_id*, numbered *number* or the project's next of that kind."""
    if number is None:
        number = await _next_number(session, project_id, kind)
    conversation = Conversation(
        kind=kind, project_id=project_id, number=number, author_id=author_id, access=access, title=title
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def get(session: AsyncSession, conversation_id: int) -> Conversation:
    """The conversation *conversation_id*; 404 when it is gone."""
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None:
        raise NotFoundError("Conversation not found")
    return conversation


async def by_ids(session: AsyncSession, ids: Collection[int]) -> dict[int, Conversation]:
    """The conversations among *ids* that exist, read afresh, by id; no right to read them is checked."""
    if not ids:
        return {}
    rows = await session.scalars(
        select(Conversation).where(Conversation.id.in_(sorted(ids))).execution_options(populate_existing=True)
    )
    return {row.id: row for row in rows}


async def lock(session: AsyncSession, conversation: Conversation) -> Conversation:
    """Take the conversation's row lock and reload it (its passage sequence is then current); 404 when gone.

    First ``ROW EXCLUSIVE`` on ``conv.conversations`` (a table lock no other
    writer waits for): it conflicts with the ``SHARE ROW EXCLUSIVE`` a
    partition step takes before the passage tables, so a writer and a step
    always meet on this table first and never deadlock on the passages
    (``specivo.core.partitioning``, "Locks first").
    """
    await announce_write(session)
    locked = await session.scalar(
        select(Conversation)
        .where(Conversation.id == conversation.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise NotFoundError("Conversation not found")
    return locked


async def lock_many(session: AsyncSession, ids: Collection[int]) -> list[Conversation]:
    """:func:`lock` for several conversations at once, in id order; those gone are left out."""
    if not ids:
        return []
    await announce_write(session)
    rows = await session.scalars(
        select(Conversation)
        .where(Conversation.id.in_(sorted(ids)))
        .order_by(Conversation.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def announce_write(session: AsyncSession) -> None:
    """``ROW EXCLUSIVE`` on ``conv.conversations``: what a writer of passages takes before anything else."""
    await session.execute(text(f"LOCK TABLE {SCHEMA}.conversations IN ROW EXCLUSIVE MODE"))


async def take_numbers(session: AsyncSession, conversation: Conversation, count: int) -> int:
    """Hand out *count* passage numbers; the first of them. The conversation's ``lock_version`` does not move."""
    last = int(
        await session.scalar(
            update(Conversation)
            .where(Conversation.id == conversation.id)
            .values(passage_sequence=Conversation.passage_sequence + count)
            .returning(Conversation.passage_sequence)
            .execution_options(synchronize_session=False)
        )
        or 0
    )
    set_committed_value(conversation, "passage_sequence", last)
    return last - count + 1


#: Core deletes what it keeps about a conversation that is about to go: ``(session, conversation id)``.
ConversationDeleted = Callable[[AsyncSession, int], Awaitable[None]]
_deleted_hooks: list[ConversationDeleted] = []


def register_deleted(hook: ConversationDeleted) -> None:
    """Call *hook* before a chat is deleted by itself; who deletes a meeting or a project sees to it there."""
    if hook not in _deleted_hooks:
        _deleted_hooks.append(hook)


async def tell_deleted(session: AsyncSession, conversation_id: int) -> None:
    ports.ensure_core()
    for hook in tuple(_deleted_hooks):
        await hook(session, conversation_id)


async def delete_conversation(session: AsyncSession, conversation_id: int) -> None:
    """Delete one conversation with everything in ``conv`` that belongs to it."""
    await session.execute(delete(Conversation).where(Conversation.id == conversation_id))


async def ids_of_project(session: AsyncSession, project_id: int) -> list[int]:
    """The ids of every conversation of *project_id*."""
    return list(await session.scalars(select(Conversation.id).where(Conversation.project_id == project_id)))


async def project_conversation_ids(session: AsyncSession, project_id: int, *, after: int, limit: int) -> list[int]:
    """One page of ids for purging soft references held by the caller."""
    return list(
        await session.scalars(
            select(Conversation.id)
            .where(Conversation.project_id == project_id, Conversation.id > after)
            .order_by(Conversation.id)
            .limit(limit)
        )
    )


async def project_purge_batches(session: AsyncSession) -> tuple[Batch, ...]:
    """Bounded deletion plan for everything the conversations package owns for a project."""
    plan = await Cascade.load(session, "conv", "conversations", "project_id")
    if plan.blocking_foreign_keys():
        raise ValueError("A conversation purge needs an explicit rule for a blocking foreign key")
    if plan.self_cascades():
        raise ValueError("A conversation purge needs an explicit rule for a self cascade")
    batches = [batch for table in plan.order for batch in (*plan.cleanup(table), plan.delete(table))]
    batches.extend(
        Batch("conv", model.__tablename__, "r.project_id = :project_id")
        for model in (ProjectCounter, ConnectCode, IdentityMemory)
    )
    return tuple(batches)


async def project_purge_blocker(session: AsyncSession, project_id: int) -> str | None:
    """Name one table with project-owned data that still needs a purge pass."""
    from sqlalchemy import exists

    for model in (Conversation, ProjectCounter, ConnectCode, IdentityMemory):
        if await session.scalar(select(exists().where(model.project_id == project_id))):
            return f"conv.{model.__tablename__}"
    return None


async def lock_project(session: AsyncSession, project_id: int) -> list[int]:
    """Row-lock every conversation of *project_id*, in id order (no deadlock with another locker); their ids."""
    return list(
        await session.scalars(
            select(Conversation.id)
            .where(Conversation.project_id == project_id)
            .order_by(Conversation.id)
            .with_for_update()
        )
    )


async def purge_project(session: AsyncSession, project_id: int) -> int:
    """Delete every conversation of *project_id*, its counters, connect codes and memory; how many went."""
    result = await session.execute(
        delete(Conversation).where(Conversation.project_id == project_id).returning(Conversation.id)
    )
    gone = len(result.all())
    await session.execute(delete(ProjectCounter).where(ProjectCounter.project_id == project_id))
    await session.execute(delete(ConnectCode).where(ConnectCode.project_id == project_id))
    await session.execute(delete(IdentityMemory).where(IdentityMemory.project_id == project_id))
    return gone


async def replace_members(
    session: AsyncSession,
    conversation_id: int,
    *,
    access: str,
    origin: str,
    roles: Mapping[int, str],
) -> None:
    """Make the members of *origin* exactly *roles* (user id to role) and set ``access``; idempotent.

    Members of other origins are kept; a user who is one already keeps that row. The users' rows are
    locked first (``People.lock_users``): one deleted meanwhile gets no row, and a delete that comes
    after waits and then removes it.
    """
    # Users first, then conv rows: the order a user's delete takes too (its row, then its after_delete in conv).
    if roles:
        alive = await ports.people().lock_users(session, roles)
        roles = {uid: role for uid, role in roles.items() if uid in alive}
    await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id, Conversation.access != access)
        .values(access=access, updated_at=func.now(), lock_version=Conversation.lock_version + 1)
        .execution_options(synchronize_session="fetch")
    )
    stale = delete(ConversationMember).where(
        ConversationMember.conversation_id == conversation_id, ConversationMember.origin == origin
    )
    if roles:
        stale = stale.where(ConversationMember.user_id.not_in(list(roles)))
    await session.execute(stale)
    if not roles:
        return
    rows = [
        {"conversation_id": conversation_id, "user_id": uid, "role": role, "origin": origin}
        for uid, role in roles.items()
    ]
    insert = pg_insert(ConversationMember).values(rows)
    await session.execute(
        insert.on_conflict_do_update(
            constraint="uq_conversation_members_conversation_user",
            set_={"role": insert.excluded.role},
            where=(ConversationMember.origin == origin) & (ConversationMember.role != insert.excluded.role),
        )
    )


async def shift_passage_times(session: AsyncSession, conversation_id: int, delta: timedelta) -> int:
    """Move the ``occurred_at`` of every passage of the conversation by *delta*; how many moved.

    For an owner whose time moved (a meeting rescheduled): a passage's time is
    the owner's start plus its offset, so one ``UPDATE`` keeps it so. The
    ids stay as they are, and so does the month partition each row was
    stored in: the partition month of a row is the month its id was built
    from when it was stored, not the month its time says now. Retention
    decides per partition by that stored month. History rows carry no time
    of their own (only offsets in ms), so nothing else changes. The caller
    holds the owner's row lock, which every writer of the passages takes
    first; then ``ROW EXCLUSIVE`` on ``conv.conversations`` and the
    conversation's row lock, as for every other writer (owner, conversation,
    passages; see :func:`lock`), so the order never inverts, also against a
    partition step. Passages loaded in the session get their new time
    (``fetch``).
    """
    if not delta:
        return 0
    await announce_write(session)
    kind = await session.scalar(select(Conversation.kind).where(Conversation.id == conversation_id).with_for_update())
    if kind is None:
        return 0
    result = await session.execute(
        update(Passage)
        .where(Passage.kind == kind, Passage.conversation_id == conversation_id)
        .values(occurred_at=Passage.occurred_at + delta)
        .execution_options(synchronize_session="fetch")
    )
    await index.shift_times(session, kind, conversation_id, delta)
    return int(cast("CursorResult[object]", result).rowcount or 0)


async def members(session: AsyncSession, conversation_id: int) -> dict[int, str]:
    """The members of a conversation: user id to role."""
    rows = await session.execute(
        select(ConversationMember.user_id, ConversationMember.role).where(
            ConversationMember.conversation_id == conversation_id
        )
    )
    return {uid: role for uid, role in rows.all()}
