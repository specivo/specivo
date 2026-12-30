"""Chats: create, read, change, delete, and their members.

The caller (a route) has checked the module, that the actor may open the
conversation (``access.find``: 404) and holds the permission (403). Every
write here then takes the steps of :mod:`specivo.conversations.access`: the
"on behalf of" guard, the row lock with the rule checked again under it, the
change, and at the end that an agent's person may still open the chat.

Members
    The author is the first owner. The list is replaced as a whole; the last
    owner cannot go (422). Only an owner or an administrator may remove or
    demote an owner, name a new one, or change the chat's access (403); anyone
    with the manage permission adds and removes plain members, also in a chat
    whose owners were deleted. A new member must be somebody the actor (and an
    agent's person) may name; a member they see as "Someone" cannot be named
    and stays. An agent may not leave out its own person (403, audited). A
    member who was added another way (``verified_identity``,
    :mod:`~specivo.conversations.services.chat_members`) keeps that origin
    until somebody changes their role. Whoever is taken out here is not
    added again by their verified link. Being a member opens the chat only together with
    ``view_conversations`` in the project. The author may open the chat
    also when they are no longer a member.
Audit
    ``conversation_connected``, ``conversation_updated``,
    ``conversation_members_changed``, ``conversation_deleted``: ids, codes
    and field names, never a title or a name.
Live events
    ``conversation.updated`` to everybody who could open the chat before or
    can after the change.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, NoReturn, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import (
    KIND_CHAT,
    KIND_EMAIL,
    ORIGIN_PERSON,
    ROLE_MEMBER,
    ROLE_OWNER,
    STATUS_PENDING,
    Conversation,
    ConversationMember,
)
from specivo.conversations.policy import (
    EVENT_CONVERSATION_CONNECTED,
    EVENT_CONVERSATION_DELETED,
    EVENT_CONVERSATION_MEMBERS_CHANGED,
    EVENT_CONVERSATION_UPDATED,
)
from specivo.conversations.schemas.conversation import (
    ConversationCreate,
    ConversationListItem,
    ConversationOut,
    ConversationUpdate,
    MemberIn,
    MemberOut,
    MembersReplace,
)
from specivo.conversations.schemas.notice import ChatNoticeOut
from specivo.conversations.schemas.people import ClientRefOut
from specivo.conversations.services import (
    chat_members,
    chat_notice,
    conversation_service,
    history_import,
    identity_memory,
    legal_hold,
    redaction_rights,
    retention,
    transcript_redaction,
)
from specivo.conversations.services.passage_reads import escape_like
from specivo.core.exceptions import ConflictError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

_FIELDS = ("title", "access", "status", "client_id", "conversation_retention_days")


@dataclass(frozen=True, slots=True)
class ConversationFilters:
    """``since`` is inclusive, ``until`` exclusive, over the last message's time (a new chat: when it was made)."""

    kind: str | None = None
    client_id: int | None = None
    status: str | None = None
    q: str | None = None
    since: datetime | None = None
    until: datetime | None = None


def _activity() -> Any:
    return func.coalesce(Conversation.last_message_at, Conversation.created_at)


def _refuse_unknown() -> NoReturn:
    raise ValidationError(_("Unknown user in the members"), field="members")


def _check_version(conversation: Conversation, lock_version: int) -> None:
    if lock_version != conversation.lock_version:
        raise ConflictError(_("The conversation was changed by someone else; reload it and try again"))


@dataclass(frozen=True, slots=True)
class _MemberChanges:
    """What turns the current members into the wanted ones."""

    added: dict[int, str]
    removed: set[int]
    role_changed: dict[int, str]

    def owners_change(self, current: Mapping[int, str]) -> bool:
        """Whether somebody becomes an owner or stops being one."""
        return (
            ROLE_OWNER in self.added.values()
            or bool(self.role_changed)
            or any(current[uid] == ROLE_OWNER for uid in self.removed)
        )

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.role_changed)

    @classmethod
    def between(cls, current: Mapping[int, str], wanted: Mapping[int, str]) -> _MemberChanges:
        return cls(
            added={uid: role for uid, role in wanted.items() if uid not in current},
            removed=set(current) - set(wanted),
            role_changed={uid: role for uid, role in wanted.items() if uid in current and current[uid] != role},
        )


class ConversationService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def list_for_reader(
        self,
        session: AsyncSession,
        project_id: int,
        reader: User,
        filters: ConversationFilters,
        offset: int,
        limit: int,
    ) -> tuple[list[Conversation], int]:
        """The project's chats and mail conversations *reader* may open, latest activity first, and how many."""
        kinds = (filters.kind,) if filters.kind is not None else (KIND_CHAT, KIND_EMAIL)
        stmt = select(Conversation).where(
            Conversation.project_id == project_id,
            await access.visible_conversations_clause(session, reader, kinds=kinds),
        )
        if filters.client_id is not None:
            if filters.client_id not in await ports.clients().refs(session, project_id, {filters.client_id}):
                return [], 0
            stmt = stmt.where(Conversation.client_id == filters.client_id)
        if filters.status is not None:
            stmt = stmt.where(Conversation.status == filters.status)
        if filters.q:
            stmt = stmt.where(Conversation.title.ilike(f"%{escape_like(filters.q)}%", escape="\\"))
        if filters.since is not None:
            stmt = stmt.where(_activity() >= filters.since)
        if filters.until is not None:
            stmt = stmt.where(_activity() < filters.until)
        total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        page = stmt.order_by(_activity().desc(), Conversation.id.desc()).offset(offset).limit(limit)
        return list(await session.scalars(page)), total

    async def items_out(
        self, session: AsyncSession, project_key: str, conversations: Sequence[Conversation], reader: User
    ) -> list[ConversationListItem]:
        """List rows for *reader*, who may open each of *conversations*."""
        ids = [c.id for c in conversations]
        counts = dict(
            (
                await session.execute(
                    select(ConversationMember.conversation_id, func.count())
                    .where(ConversationMember.conversation_id.in_(ids))
                    .group_by(ConversationMember.conversation_id)
                )
            )
            .tuples()
            .all()
        )
        authors = {c.author_id for c in conversations if c.author_id is not None}
        people = await ports.people().people_out(session, reader, authors)
        clients = await _clients(session, conversations)
        notices = await chat_notice.shown(session, conversations)
        return [
            ConversationListItem(
                **_fields(c, project_key, clients, notices),
                author=_of(people, c.author_id),
                member_count=counts.get(c.id, 0),
            )
            for c in conversations
        ]

    async def to_out(
        self, session: AsyncSession, project_key: str, conversation: Conversation, reader: User
    ) -> ConversationOut:
        """The conversation with its members, as *reader*, who may open it, sees them."""
        rows = list(
            await session.scalars(
                select(ConversationMember)
                .where(ConversationMember.conversation_id == conversation.id)
                .order_by(ConversationMember.id)
            )
        )
        named = {row.user_id for row in rows} | ({conversation.author_id} - {None})
        people = await ports.people().people_out(session, reader, cast("set[int]", named))
        clients = await _clients(session, [conversation])
        notices = await chat_notice.shown(session, [conversation])
        return ConversationOut(
            **_fields(conversation, project_key, clients, notices),
            author=_of(people, conversation.author_id),
            member_count=len(rows),
            conversation_retention_days=conversation.conversation_retention_days,
            legal_hold=await legal_hold.shown_to(session, conversation, reader),
            history_import=await history_import.shown_to(session, conversation, reader),
            members=[
                MemberOut(
                    user=people[row.user_id], role=cast("Any", row.role), origin=row.origin, created_at=row.created_at
                )
                for row in rows
            ],
        )

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def create(
        self, session: AsyncSession, project_id: int, data: ConversationCreate, actor: User
    ) -> Conversation:
        """A new chat, numbered next in its project; *actor* is its author and first owner."""
        await access.guard(session, actor, access.MANAGE, project_id)
        roles = {m.user_id: m.role for m in data.members} | {actor.id: ROLE_OWNER}
        await self._usable(session, actor, set(roles) - {actor.id})
        await self._lock_users(session, roles)
        actor = await access.lock_project_for_chat_write(
            session, actor, project_id, denial_message=_("You no longer have permission to create a conversation")
        )
        chat = await conversation_service.create(
            session, kind=KIND_CHAT, project_id=project_id, author_id=actor.id, access=data.access, title=data.title
        )
        self._add(session, chat, roles, actor)
        await session.flush()
        await access.person_opens(session, actor, access.MANAGE, chat)
        await self._audit(session, chat, actor, EVENT_CONVERSATION_CONNECTED, {"members": len(roles)})
        await self._announce(session, chat, actor, (), ["created"])
        return chat

    async def update(
        self, session: AsyncSession, conversation: Conversation, data: ConversationUpdate, actor: User
    ) -> Conversation:
        """Change the title, the access or the status (archive); 409 when *data* names an older version."""
        await access.guard(session, actor, access.MANAGE, conversation.project_id, conversation=conversation)
        chat = await access.recheck_under_lock(session, actor, access.MANAGE, conversation)
        _check_version(chat, data.lock_version)
        wanted = {name: getattr(data, name) for name in _FIELDS if name in data.model_fields_set}
        if data.client_id is not None:
            await require_client(session, actor, chat.project_id, data.client_id, chat.client_id)
        changed = [name for name, value in wanted.items() if getattr(chat, name) != value]
        if not changed:
            return chat
        if "status" in changed and chat.status == STATUS_PENDING:
            # Not archived either: from there it could be made active without ever being confirmed.
            raise ValidationError(_("A pending conversation cannot change its status"), field="status")
        kept_days = chat.conversation_retention_days
        if "conversation_retention_days" in changed and data.conversation_retention_days is not None:
            await _require_may_expire(session, actor, chat, data.conversation_retention_days)
        if "access" in changed:
            await access.require_owner(session, actor, access.MANAGE, chat)
        before = await access.reader_ids(session, chat)
        for name in changed:
            setattr(chat, name, wanted[name])
        await session.flush()
        await access.person_opens(session, actor, access.MANAGE, chat)
        details: dict[str, Any] = {"changed": changed}
        if "conversation_retention_days" in changed:
            details |= {"old_days": kept_days, "new_days": chat.conversation_retention_days}
        await self._audit(session, chat, actor, EVENT_CONVERSATION_UPDATED, details)
        await self._announce(session, chat, actor, before, changed)
        return chat

    async def replace_members(
        self, session: AsyncSession, conversation: Conversation, data: MembersReplace, actor: User
    ) -> Conversation:
        """Make the members exactly *data*, besides those *actor* may not name; see the module docstring."""
        await access.guard(session, actor, access.MANAGE, conversation.project_id, conversation=conversation)
        # Users first, then the conversation: the order a user's delete takes.
        named = {m.user_id for m in data.members} | set(await conversation_service.members(session, conversation.id))
        alive = await ports.people().lock_users(session, named)
        chat = await access.recheck_under_lock(session, actor, access.MANAGE, conversation)
        _check_version(chat, data.lock_version)
        current = await conversation_service.members(session, chat.id)
        wanted = await self._wanted(session, actor, current, data.members)
        changes = _MemberChanges.between(current, wanted)
        if not set(changes.added) <= alive:
            _refuse_unknown()
        person = access.acts_for_person(actor)
        if person in changes.removed:
            await access.refuse_for_person(session, actor, access.MANAGE, chat.project_id)
        if changes.owners_change(current):
            await access.require_owner(session, actor, access.MANAGE, chat)
        if ROLE_OWNER in current.values() and ROLE_OWNER not in wanted.values():
            raise ValidationError(_("A conversation needs at least one owner"), field="members")
        if not changes:
            return chat
        before = await access.reader_ids(session, chat)
        await self._apply(session, chat, changes, actor)
        await access.person_opens(session, actor, access.MANAGE, chat)
        await self._audit(
            session,
            chat,
            actor,
            EVENT_CONVERSATION_MEMBERS_CHANGED,
            {
                "added": sorted(changes.added),
                "removed": sorted(changes.removed),
                "role_changed": sorted(changes.role_changed),
                "origin": ORIGIN_PERSON,
            },
        )
        await self._announce(session, chat, actor, before, ["members"])
        return chat

    async def delete(self, session: AsyncSession, conversation: Conversation, actor: User) -> None:
        """Delete the chat with its messages, history, redactions and members, for good.

        When text of it is hidden and not purged, only who may purge that (403): the words kept for
        administrators go too. 409 while a legal hold keeps it. Deleting the project asks nobody again
        and takes its chats along.
        """
        await access.guard(session, actor, access.DELETE, conversation.project_id, conversation=conversation)
        chat = await access.recheck_under_lock(session, actor, access.DELETE, conversation)
        if chat.legal_hold:
            raise await retention.kept_from(session, chat.project_id, actor)
        if await transcript_redaction.keeps_hidden_text(session, chat):
            await redaction_rights.require_purge(session, actor, chat.project_id)
        readers = await access.reader_ids(session, chat)
        await self._audit(session, chat, actor, EVENT_CONVERSATION_DELETED, {})
        await ports.journal().changed(session, chat, actor, readers, ["deleted"])
        guests = await identity_memory.named_in(session, chat.id)
        if guests:
            await ports.people().lock_external_changes(session, chat.project_id)
        await conversation_service.tell_deleted(session, chat.id)
        await conversation_service.delete_conversation(session, chat.id)
        await identity_memory.let_go(session, chat, guests)

    # ------------------------------------------------------------------
    # Members
    # ------------------------------------------------------------------

    async def _wanted(
        self, session: AsyncSession, actor: User, current: Mapping[int, str], requested: Sequence[MemberIn]
    ) -> dict[int, str]:
        """The members to have: *requested*, and the current ones *actor* may not name.

        422 for a new user they may not name, and the same for a current member hidden from them, so
        the answer does not tell who is in the chat.
        """
        unnamed = set(current) - await ports.people().nameable_ids(session, actor, set(current))
        wanted = {m.user_id: str(m.role) for m in requested}
        if unnamed & set(wanted):
            _refuse_unknown()
        await self._usable(session, actor, set(wanted) - set(current))
        return {**{uid: current[uid] for uid in unnamed}, **wanted}

    async def _usable(self, session: AsyncSession, actor: User, user_ids: set[int]) -> None:
        if user_ids and await ports.people().usable_ids(session, actor, user_ids) != user_ids:
            _refuse_unknown()

    async def _lock_users(self, session: AsyncSession, user_ids: Iterable[int]) -> None:
        """Lock the users about to be named, so one deleted meanwhile is refused and leaves no row behind."""
        wanted = set(user_ids)
        if await ports.people().lock_users(session, wanted) != wanted:
            _refuse_unknown()

    def _add(self, session: AsyncSession, chat: Conversation, roles: Mapping[int, str], actor: User) -> None:
        session.add_all(
            ConversationMember(
                conversation_id=chat.id, user_id=uid, role=role, origin=ORIGIN_PERSON, added_by_id=actor.id
            )
            for uid, role in roles.items()
        )

    async def _apply(self, session: AsyncSession, chat: Conversation, changes: _MemberChanges, actor: User) -> None:
        mine = ConversationMember.conversation_id == chat.id
        if changes.removed:
            await session.execute(
                delete(ConversationMember).where(mine, ConversationMember.user_id.in_(changes.removed))
            )
        for role in (ROLE_OWNER, ROLE_MEMBER):
            ids = [uid for uid, wanted in changes.role_changed.items() if wanted == role]
            if ids:
                await session.execute(
                    update(ConversationMember)
                    .where(mine, ConversationMember.user_id.in_(ids))
                    .values(role=role, origin=ORIGIN_PERSON)
                )
        self._add(session, chat, changes.added, actor)
        await chat_members.note_by_hand(session, chat, added=set(changes.added), removed=changes.removed)
        # The list is part of the conversation: its version moves, so a stale page's change is refused.
        chat.updated_at = func.now()
        await session.flush()
        await session.refresh(chat)

    # ------------------------------------------------------------------
    # Audit and events
    # ------------------------------------------------------------------

    async def _audit(
        self, session: AsyncSession, chat: Conversation, actor: User, event: str, details: dict[str, Any]
    ) -> None:
        state = {"access": chat.access, "status": chat.status}
        await ports.journal().audit(session, chat, actor, event, {**state, **details})

    async def _announce(
        self, session: AsyncSession, chat: Conversation, actor: User, before: Iterable[int], fields: Sequence[str]
    ) -> None:
        readers = set(before) | await access.reader_ids(session, chat)
        await ports.journal().changed(session, chat, actor, readers, fields)


def _of(people: Mapping[int, Any], user_id: int | None) -> Any:
    return people.get(user_id) if user_id is not None else None


async def require_client(
    session: AsyncSession, actor: User, project_id: int, client_id: int, current: int | None = None
) -> None:
    """422 unless *actor* may give a chat of the project this client; says the same whatever is wrong with it."""
    if not await ports.clients().may_choose(session, actor, project_id, client_id, current):
        raise ValidationError(_("This is not a client of the project"), field="client_id")


async def _require_may_expire(session: AsyncSession, actor: User, chat: Conversation, days: int) -> None:
    """A shorter time deletes messages for good, so it needs the right to delete chats (403); 422 for too many days."""
    kept = chat.conversation_retention_days
    if (kept is None or days < kept) and not await access.may_write(session, actor, chat.project_id, access.DELETE):
        raise PermissionDeniedError(_("Only who may delete conversations may keep their messages for a shorter time"))
    retention.require_shorter(days, (chat.kind,))


async def _clients(session: AsyncSession, conversations: Sequence[Conversation]) -> dict[int, ClientRefOut]:
    """The clients of *conversations*, all of one project, by conversation; a client unlinked since is left out."""
    named = {c.id: c.client_id for c in conversations if c.client_id is not None}
    if not named:
        return {}
    refs = await ports.clients().refs(session, conversations[0].project_id, named.values())
    return {cid: refs[client_id] for cid, client_id in named.items() if client_id in refs}


def _fields(
    conversation: Conversation,
    project_key: str,
    clients: Mapping[int, ClientRefOut],
    notices: Mapping[int, ChatNoticeOut],
) -> dict[str, Any]:
    return {
        "ref": access.format_ref(conversation.kind, project_key, conversation.number),
        "kind": conversation.kind,
        "number": conversation.number,
        "title": conversation.title,
        "access": conversation.access,
        "status": conversation.status,
        "client": clients.get(conversation.id),
        "notice": notices[conversation.id],
        "last_message_at": conversation.last_message_at,
        "lock_version": conversation.lock_version,
        "created_at": conversation.created_at,
        "updated_at": conversation.updated_at,
    }
