"""Verified links: whose the accounts of a chat source are, and what a link gives.

Linking
    A user makes a code (:mod:`~specivo.conversations.services.link_codes`)
    and sends it to the bot from their account. The bot passes it on with the
    account's stable id, for its own source only. An unknown, used or expired
    code is 422 ``link_code_invalid`` for all of them alike. An account that is
    another user's already is 409 ``account_already_linked``: that user, or an
    administrator, removes the link first. An administrator may also set a link.
    Before that the bot asks whose code it is (:func:`check_code`) and lets the
    sender confirm: the same refusals, and the code stays usable.
Periods
    An account can change hands, so every change of its link (set, removed,
    moved to another user) starts a new period of the account: its speakers
    are retired (``Speaker.retired_at``) in all chats of the source, whoever
    they are mapped to, and what a project remembered of the account is
    forgotten. What was written stays as it was mapped; the next messages get
    a new speaker, matched as any other. Mappings and memberships look at the
    present period only, and an event that arrives late goes by its own time
    (``ingest_batch.speaker_of``). The one exception is the account's **first** link:
    speakers nobody mapped, or mapped to that very user, go on as theirs.
    ``ChatIdentity.verified_at`` stays after a link is removed and says that
    there was one.
What a link gives
    The user is mapped (``auto``) in every chat of the source where the
    account is, at once for what a first link takes over, else with the next
    message. Where the account wrote something in the period, the user becomes
    a member (:mod:`~specivo.conversations.services.chat_members`). A code
    does this at once only in the projects the bot may send to now
    (:func:`~specivo.conversations.services.ingest_access.may_ingest`), an
    administrator's link in all of them. The rest, and later chats: at ingest
    (:mod:`~specivo.conversations.services.chat_identities`). Messages that only
    an export file has count for neither: whoever imported it chose the sender.
What removing it takes back
    The memberships it gave, except where another account of the user in the
    same source writes too.
Locks, in this order
    The users, the source (against every batch of it, so no chat gets a new
    speaker meanwhile), the code, the account, the chats by id.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import Select, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import KIND_CHAT, Conversation
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import MAPPED_AUTO, Passage, Speaker
from specivo.conversations.models.source import Source
from specivo.conversations.policy import EVENT_ACCOUNT_LINKED, EVENT_ACCOUNT_UNLINKED, EVENT_LINK_CODE_CHECKED
from specivo.conversations.schemas.chat_people import (
    AccountLinkedOut,
    AccountLinkIn,
    AccountSourceOut,
    ChatAccountOut,
    LinkCodeCheckedOut,
    RecordingPreferenceOut,
    SourceAccountOut,
)
from specivo.conversations.services import (
    chat_members,
    chat_text,
    erasure_blocks,
    identity_memory,
    ingest_access,
    link_codes,
)
from specivo.conversations.services.conversation_service import lock_many
from specivo.conversations.services.file_messages import wrote_themselves
from specivo.core.constants import TRANSCRIPT_MAX_SPEAKER_CHARS
from specivo.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

BY_CODE = "code"
BY_USER = "user"
BY_ADMINISTRATOR = "administrator"
#: The account belongs to somebody whose data was erased, and who is not recorded.
CODE_ACCOUNT_ERASED = "account_erased"


@dataclass(frozen=True, slots=True)
class _Link:
    """Whose an account is or was, and who says so."""

    identity: ChatIdentity
    user_id: int
    actor: User
    by: str


class _Present(NamedTuple):
    """The speaker of an account's present period in one chat."""

    speaker: Speaker
    #: Whether the source has sent a message of theirs.
    wrote: bool
    #: Whether all their messages are known only from an export file.
    of_file: bool


# ---------------------------------------------------------------------------
# The bot service
# ---------------------------------------------------------------------------


async def check_code(session: AsyncSession, source_id: int, data: AccountLinkIn, actor: User) -> LinkCodeCheckedOut:
    """Whose code it is, so that its sender can confirm before :func:`link_with_code`; uses nothing up.

    Refused as linking would be, and audited when it is not refused too: the answer names a user.
    """
    source = await ingest_access.open_source(session, source_id, actor)
    code = await link_codes.find_usable(session, data.link_code)
    if code is None or not await _is_person(session, code.user_id):
        raise await _code_invalid(session, source, actor)
    linked_to = await _linked_user(session, source.id, data.external_user_id)
    if linked_to is not None and linked_to != code.user_id:
        raise await _linked_already(session, source, actor)
    await ports.journal().audit_source(session, source.id, actor, EVENT_LINK_CODE_CHECKED, {"user_id": code.user_id})
    return LinkCodeCheckedOut(user_display_name=await _told_name(session, code.user_id))


async def link_with_code(session: AsyncSession, source_id: int, data: AccountLinkIn, actor: User) -> AccountLinkedOut:
    """Link the account to the user whose code it sent; the code is used up."""
    source = await ingest_access.open_source(session, source_id, actor)
    found = await link_codes.find_usable(session, data.link_code)
    if found is None:
        raise await _code_invalid(session, source, actor)
    user_id = found.user_id
    await ports.people().lock_users(session, {user_id})
    source = await ingest_access.open_source(session, source_id, actor, lock_for="connect")
    code = await link_codes.find_usable(session, data.link_code, locked=True)
    if code is None or not await _is_person(session, user_id):
        raise await _code_invalid(session, source, actor)
    identity = await _account(session, source, data.external_user_id, data.display_name, data.username)
    if identity.user_id is not None and identity.user_id != user_id:
        raise await _linked_already(session, source, actor)
    await session.delete(code)
    await _give(session, _Link(identity, user_id, actor, BY_CODE))
    return AccountLinkedOut(
        external_user_id=identity.external_user_id,
        user_display_name=await _told_name(session, user_id),
        verified_at=_since(identity),
    )


async def _told_name(session: AsyncSession, user_id: int) -> str:
    """The user's name for the bot to repeat, on one clean line: people choose their own names.

    Whoever was talked into sending somebody else's code sees here whose it is.
    """
    name = chat_text.one_line(await ports.people().display_name(session, user_id), TRANSCRIPT_MAX_SPEAKER_CHARS)
    return name or _("Someone")


async def _linked_already(session: AsyncSession, source: Source, actor: User) -> AppError:
    await ingest_access.refused(session, source.id, actor, ingest_access.CODE_ACCOUNT_LINKED)
    return AppError(
        code=ingest_access.CODE_ACCOUNT_LINKED,
        message=_("This account is linked to somebody else. They, or an administrator, can remove that link."),
        status_code=409,
        field="external_user_id",
    )


async def _code_invalid(session: AsyncSession, source: Source, actor: User) -> AppError:
    await ingest_access.refused(session, source.id, actor, ingest_access.CODE_LINK_CODE_INVALID)
    return AppError(
        code=ingest_access.CODE_LINK_CODE_INVALID,
        message=_("The code is not valid. It works once, for 30 minutes; ask for a new one."),
        status_code=422,
        field="link_code",
    )


# ---------------------------------------------------------------------------
# The user
# ---------------------------------------------------------------------------


async def list_own(session: AsyncSession, user: User) -> list[ChatAccountOut]:
    """The accounts linked to *user*, oldest link first."""
    rows = await session.execute(
        select(ChatIdentity, Source)
        .join(Source, Source.id == ChatIdentity.source_id)
        .where(ChatIdentity.user_id == user.id)
        .order_by(ChatIdentity.verified_at, ChatIdentity.id)
    )
    return [
        ChatAccountOut(
            id=identity.id,
            source=AccountSourceOut(id=source.id, kind=source.kind, name=source.name),
            external_user_id=identity.external_user_id,
            display_name=identity.display_name,
            username=identity.username,
            verified_at=_since(identity),
        )
        for identity, source in rows
    ]


async def unlink_own(session: AsyncSession, identity_id: int, user: User) -> None:
    """Remove *user*'s own link; 404 for an account that is not theirs."""
    link_codes.require_signed_in(user)
    source_id = await session.scalar(
        select(ChatIdentity.source_id).where(ChatIdentity.id == identity_id, ChatIdentity.user_id == user.id)
    )
    if source_id is None:
        raise _not_linked()
    await ports.people().lock_users(session, {user.id})
    await _lock_source(session, source_id)
    identity = await session.scalar(_locked().where(ChatIdentity.id == identity_id, ChatIdentity.user_id == user.id))
    if identity is None:
        raise _not_linked()
    await _take_back(session, _Link(identity, user.id, user, BY_USER))


# ---------------------------------------------------------------------------
# Administrators
# ---------------------------------------------------------------------------


async def list_linked(
    session: AsyncSession, source_id: int, reader: User, offset: int, limit: int
) -> tuple[list[SourceAccountOut], int]:
    """The linked accounts of a source, oldest link first."""
    await _find_source(session, source_id)
    linked = (ChatIdentity.source_id == source_id, ChatIdentity.user_id.is_not(None))
    total = int(await session.scalar(select(func.count()).select_from(ChatIdentity).where(*linked)) or 0)
    rows = list(
        await session.scalars(
            select(ChatIdentity)
            .where(*linked)
            .order_by(ChatIdentity.verified_at, ChatIdentity.id)
            .offset(offset)
            .limit(limit)
        )
    )
    return await _accounts_out(session, rows, reader), total


async def set_link(
    session: AsyncSession, source_id: int, external_user_id: str, user_id: int, admin: User
) -> SourceAccountOut:
    """Say that the account is *user_id*'s, in place of whoever it was."""
    await _find_source(session, source_id)
    before = await _linked_user(session, source_id, external_user_id)
    alive = await ports.people().lock_users(session, {uid for uid in (user_id, before) if uid is not None})
    if user_id not in alive or not await _is_person(session, user_id):
        raise ValidationError(_("Unknown user"), field="user_id")
    source = await _lock_source(session, source_id)
    admin = await _recheck_admin(session, admin)
    identity = await _account(session, source, external_user_id)
    if identity.user_id != before:
        raise ConflictError(_("The link was changed by someone else; reload it and try again"))
    if before is not None and before != user_id:
        await _take_back(session, _Link(identity, before, admin, BY_ADMINISTRATOR))
    await _give(session, _Link(identity, user_id, admin, BY_ADMINISTRATOR))
    return (await _accounts_out(session, [identity], admin))[0]


async def remove_link(session: AsyncSession, source_id: int, external_user_id: str, admin: User) -> None:
    """Remove the account's link, whoever's it is; 404 when it has none."""
    user_id = await _linked_user(session, source_id, external_user_id)
    if user_id is None:
        raise _not_linked()
    await ports.people().lock_users(session, {user_id})
    await _lock_source(session, source_id)
    identity = await session.scalar(
        _locked().where(
            ChatIdentity.source_id == source_id,
            ChatIdentity.external_user_id == external_user_id,
            ChatIdentity.user_id == user_id,
        )
    )
    if identity is None:
        raise _not_linked()
    admin = await _recheck_admin(session, admin)
    await _take_back(session, _Link(identity, user_id, admin, BY_ADMINISTRATOR))


async def _recheck_admin(session: AsyncSession, admin: User) -> User:
    core = ports.access()
    admin = await core.refresh_write_actor(session, admin)
    if not core.is_instance_admin(admin):
        raise PermissionDeniedError(_("Admin access required"))
    return admin


# ---------------------------------------------------------------------------
# Who is not recorded
# ---------------------------------------------------------------------------


async def ask_not_to_record(
    session: AsyncSession, source_id: int, external_user_id: str, value: bool, actor: User
) -> RecordingPreferenceOut:
    """The person told the bot whether what they send may be stored; also while the source is paused.

    While their data is erased nothing is stored anyway; a wish not to be recorded then outlives the erasure. An
    erased person who is not recorded stays so, and no row with their account's id is made.
    """
    source = await ingest_access.open_source(session, source_id, actor, lock_for="connect", active=False)
    if await _stays_blocked(session, source, external_user_id, value, actor, BY_USER):
        return erasure_blocks.preference_out(external_user_id, do_not_record=True)
    return await _record_or_not(session, source, external_user_id, value, actor, BY_USER)


async def _stays_blocked(
    session: AsyncSession, source: Source, external_user_id: str, value: bool, actor: User, by: str
) -> bool:
    if value:
        return await erasure_blocks.keep(session, source.id, external_user_id, actor, by)
    return await erasure_blocks.is_blocked(session, source.id, external_user_id)


async def set_recorded(
    session: AsyncSession, source_id: int, external_user_id: str, value: bool, admin: User
) -> RecordingPreferenceOut:
    """An administrator says whether the account is recorded; False also lifts the block of a finished erasure."""
    source = await _lock_source(session, source_id)
    blocked = await _stays_blocked(session, source, external_user_id, value, admin, BY_ADMINISTRATOR)
    if blocked and (value or not await erasure_blocks.lift(session, source.id, external_user_id)):
        return erasure_blocks.preference_out(external_user_id, do_not_record=True)
    if blocked:  # the row that says so is gone, and lifting it is audited like the preference it was
        (await _account(session, source, external_user_id)).do_not_record = True
    return await _record_or_not(session, source, external_user_id, value, admin, BY_ADMINISTRATOR)


async def _record_or_not(
    session: AsyncSession, source: Source, external_user_id: str, value: bool, actor: User, by: str
) -> RecordingPreferenceOut:
    identity = await _account(session, source, external_user_id)
    await erasure_blocks.set_preference(session, identity, value, actor, by)
    return erasure_blocks.preference_out(external_user_id, do_not_record=identity.do_not_record)


# ---------------------------------------------------------------------------
# What a link gives and takes back
# ---------------------------------------------------------------------------


async def _give(session: AsyncSession, link: _Link) -> None:
    """Store the link and begin the account's period; map and admit the user where its speakers are theirs."""
    identity = link.identity
    changed, first, now = identity.user_id != link.user_id, identity.verified_at is None, datetime.now(UTC)
    if changed:
        identity.user_id, identity.verified_at = link.user_id, now
        if not first:
            identity.period_started_at = now
        await session.flush()
        await _audit(session, link, EVENT_ACCOUNT_LINKED)
    chats = await lock_many(session, await _chats_of(session, identity))
    speakers = await _speakers(session, identity, [chat.id for chat in chats])
    if changed:
        others = {s.speaker.id for s in speakers.values() if not (first and _may_adopt(s.speaker, link.user_id))}
        await _end_period(session, link, [c for c in chats if speakers[c.id].speaker.id in others], now)
        chats = [c for c in chats if speakers[c.id].speaker.id not in others]
    for chat in await _reached(session, link, chats):
        speaker, wrote, of_file = speakers[chat.id]
        if speaker.mapped_by is None and not of_file:
            speaker.user_id, speaker.mapped_by = link.user_id, MAPPED_AUTO
            await session.flush()
            await _announce(session, chat, link.actor)
        if wrote:
            await chat_members.add_verified(session, chat, {link.user_id}, link.actor)


def _may_adopt(speaker: Speaker, user_id: int) -> bool:
    """Whether the account's first link takes the speaker over: it was not said to be anybody else."""
    return speaker.mapped_by is None or speaker.user_id == user_id


async def _reached(session: AsyncSession, link: _Link, chats: Sequence[Conversation]) -> list[Conversation]:
    """Those of *chats* where the link gives something now; see the module docstring."""
    if link.by != BY_CODE:
        return list(chats)
    ports.access().forget_cached(session)
    projects = sorted({chat.project_id for chat in chats})
    allowed = {p for p in projects if await ingest_access.may_ingest(session, link.actor, p)}
    return [chat for chat in chats if chat.project_id in allowed]


async def _take_back(session: AsyncSession, link: _Link) -> None:
    """Remove the link, end the account's period, and remove the memberships only the link gave."""
    identity, now = link.identity, datetime.now(UTC)
    identity.user_id, identity.period_started_at = None, now  # verified_at stays: the account was somebody's
    await session.flush()
    await _audit(session, link, EVENT_ACCOUNT_UNLINKED)
    chats = await lock_many(session, await _chats_of(session, identity))
    kept = await _written_by_others_of(session, identity.source_id, link.user_id, [chat.id for chat in chats])
    await _end_period(session, link, chats, now)
    for chat in chats:
        if chat.id not in kept:
            await chat_members.withdraw_verified(session, chat, link.user_id, link.actor)


async def _end_period(session: AsyncSession, link: _Link, chats: Sequence[Conversation], at: datetime) -> None:
    """End the account's speaker in each of *chats*, whoever it is mapped to, and what projects remember of it.

    Under the locks of all its chats: a mapping by hand holds its chat and then writes the memory.
    """
    await identity_memory.forget_account(session, link.identity.source_id, link.identity.external_user_id)
    await session.execute(
        update(Speaker)
        .where(
            Speaker.conversation_id.in_([chat.id for chat in chats]),
            Speaker.external_user_id == link.identity.external_user_id,
            Speaker.retired_at.is_(None),
        )
        .values(retired_at=at)
        .execution_options(synchronize_session=False)
    )
    for chat in chats:
        await _announce(session, chat, link.actor)


async def _announce(session: AsyncSession, chat: Conversation, actor: User) -> None:
    await ports.journal().changed(session, chat, actor, await access.reader_ids(session, chat), ["speakers"])


async def _written_by_others_of(
    session: AsyncSession, source_id: int, user_id: int, conversation_ids: Iterable[int]
) -> set[int]:
    """The conversations where another linked account of the user writes."""
    rows = await session.scalars(
        select(Speaker.conversation_id)
        .join(ChatIdentity, ChatIdentity.external_user_id == Speaker.external_user_id)
        .where(
            ChatIdentity.source_id == source_id,
            ChatIdentity.user_id == user_id,
            Speaker.conversation_id.in_(sorted(conversation_ids)),
            Speaker.retired_at.is_(None),
            wrote_themselves(),
        )
    )
    return set(rows)


def _has_messages() -> ColumnElement[bool]:
    return exists(select(Passage.id).where(Passage.kind == KIND_CHAT, Passage.speaker_id == Speaker.id))


async def _chats_of(session: AsyncSession, identity: ChatIdentity) -> set[int]:
    """The chats of the source where the account has a speaker of its present period."""
    rows = await session.scalars(
        select(Speaker.conversation_id)
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(
            Conversation.source_id == identity.source_id,
            Conversation.kind == KIND_CHAT,
            Speaker.external_user_id == identity.external_user_id,
            Speaker.retired_at.is_(None),
        )
    )
    return set(rows)


async def _speakers(
    session: AsyncSession, identity: ChatIdentity, conversation_ids: Sequence[int]
) -> dict[int, _Present]:
    """By conversation: the account's present speaker."""
    rows = await session.execute(
        select(Speaker, wrote_themselves(), _has_messages())
        .where(
            Speaker.conversation_id.in_(conversation_ids),
            Speaker.external_user_id == identity.external_user_id,
            Speaker.retired_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    return {
        speaker.conversation_id: _Present(speaker, bool(wrote), of_file=bool(named) and not wrote)
        for speaker, wrote, named in rows
    }


async def _audit(session: AsyncSession, link: _Link, event: str) -> None:
    details = {"identity_id": link.identity.id, "user_id": link.user_id, "by": link.by}
    await ports.journal().audit_source(session, link.identity.source_id, link.actor, event, details)


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


async def _is_person(session: AsyncSession, user_id: int) -> bool:
    """Whether the user is active, real and no service account."""
    return await ports.people().find_user(session, (), user_id=user_id, login=None) is not None


async def _find_source(session: AsyncSession, source_id: int) -> Source:
    source = await session.get(Source, source_id)
    if source is None:
        raise NotFoundError(_("Source not found"))
    return source


async def _lock_source(session: AsyncSession, source_id: int) -> Source:
    """The source, with no batch of it running until the transaction ends."""
    source = await session.scalar(
        select(Source)
        .where(Source.id == source_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if source is None:
        raise NotFoundError(_("Source not found"))
    return source


def _locked() -> Select[ChatIdentity]:
    return select(ChatIdentity).with_for_update().execution_options(populate_existing=True)


async def _linked_user(session: AsyncSession, source_id: int, external_user_id: str) -> int | None:
    return await session.scalar(
        select(ChatIdentity.user_id).where(
            ChatIdentity.source_id == source_id, ChatIdentity.external_user_id == external_user_id
        )
    )


async def _account(
    session: AsyncSession,
    source: Source,
    external_user_id: str,
    display_name: str | None = None,
    username: str | None = None,
) -> ChatIdentity:
    """The account's row, locked; made when the source never named the account. Names given are taken over."""
    if await erasure_blocks.is_blocked(session, source.id, external_user_id):
        raise AppError(
            code=CODE_ACCOUNT_ERASED,
            message=_("The data of this account was erased, and it is not recorded. It cannot be linked."),
            status_code=409,
            field="external_user_id",
        )
    now = datetime.now(UTC)
    names = {
        name: value
        for name, given in (("display_name", display_name), ("username", username))
        if (value := chat_text.one_line(given, TRANSCRIPT_MAX_SPEAKER_CHARS)) is not None
    }
    stmt = insert(ChatIdentity).values(
        source_id=source.id, external_user_id=external_user_id, first_seen_at=now, last_seen_at=now, **names
    )
    await session.execute(
        stmt.on_conflict_do_update(constraint="identities_pkey", set_={**names, "last_seen_at": now})
        if names
        else stmt.on_conflict_do_nothing(constraint="identities_pkey")
    )
    row = await session.scalar(
        _locked().where(ChatIdentity.source_id == source.id, ChatIdentity.external_user_id == external_user_id)
    )
    if row is None:  # nothing deletes accounts of a locked source
        raise NotFoundError(_("Account not found"))
    return row


def _since(identity: ChatIdentity) -> datetime:
    if identity.verified_at is None:
        raise ValueError("the account is not linked")
    return identity.verified_at


def _not_linked() -> NotFoundError:
    return NotFoundError(_("Linked account not found"))


async def _accounts_out(session: AsyncSession, rows: Sequence[ChatIdentity], reader: User) -> list[SourceAccountOut]:
    people = await ports.people().people_out(session, reader, {r.user_id for r in rows if r.user_id is not None})
    return [
        SourceAccountOut(
            external_user_id=r.external_user_id,
            display_name=r.display_name,
            username=r.username,
            user=people[r.user_id],
            verified_at=_since(r),
        )
        for r in rows
        if r.user_id is not None
    ]
