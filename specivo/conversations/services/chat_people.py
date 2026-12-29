"""The people of a chat: who wrote, who each of them is, and mapping them by hand.

The list shows every speaker with their messages, mapping and role
(:mod:`~specivo.conversations.services.speaker_roles`). To somebody who may
map, a speaker nobody mapped yet comes with suggestions: users of the project
or the chat, and external participants, whose name or login is the speaker's.
Only people the reader, and the person an agent acts for, may see are
suggested. A suggestion is never applied by itself.

Mapping goes through :class:`~specivo.conversations.services.speaker_service.SpeakerService`,
as in a meeting: the same checks, the same record of who mapped and for whom.
It lets nobody into the chat and is not a verified link.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import KIND_CHAT, Conversation, ConversationMember
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Passage, Speaker, normalize_label
from specivo.conversations.ports import Candidate
from specivo.conversations.schemas.chat_people import ChatPersonIn, ChatPersonOut, SuggestionOut
from specivo.conversations.schemas.people import ExternalParticipantOut
from specivo.conversations.schemas.speaker import SpeakerMappingIn
from specivo.conversations.services.file_messages import wrote_themselves
from specivo.conversations.services.speaker_names import people_of, speaker_out
from specivo.conversations.services.speaker_roles import speaker_roles
from specivo.conversations.services.speaker_service import SpeakerService
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in

if TYPE_CHECKING:
    from specivo.models.user import User

#: Suggestions for one speaker.
MAX_SUGGESTIONS = 5
_speakers = SpeakerService()


async def list_people(
    session: AsyncSession, chat: Conversation, reader: User, offset: int, limit: int
) -> tuple[list[ChatPersonOut], int]:
    """The speakers in the order of their first messages, those without one last, and how many there are.

    The caller checked that *reader* may open the chat. The number of statements does not depend on the speakers.
    """
    total = int(
        await session.scalar(select(func.count()).select_from(Speaker).where(Speaker.conversation_id == chat.id)) or 0
    )
    written = _written(Passage.conversation_id == chat.id)
    rows = await session.execute(
        select(Speaker, written.c.count, written.c.first, written.c.last)
        .outerjoin(written, written.c.speaker_id == Speaker.id)
        .where(Speaker.conversation_id == chat.id)
        .order_by(written.c.first.asc().nulls_last(), Speaker.id)
        .offset(offset)
        .limit(limit)
    )
    return await _people_out(session, chat, reader, list(rows)), total


async def get_person(session: AsyncSession, chat: Conversation, speaker_id: int, reader: User) -> ChatPersonOut:
    """One speaker of the chat; 404 for a speaker of another one."""
    speaker = await session.scalar(
        select(Speaker)
        .where(Speaker.id == speaker_id, Speaker.conversation_id == chat.id)
        .execution_options(populate_existing=True)
    )
    if speaker is None:
        raise NotFoundError(_("Speaker not found"))
    return await _person_out(session, chat, speaker, reader)


async def map_person(
    session: AsyncSession, chat: Conversation, speaker_id: int, data: ChatPersonIn, actor: User
) -> ChatPersonOut:
    """Say who the speaker is; 404 for a speaker of another chat, 422 for somebody *actor* may not name."""
    if data.user_id is not None or data.user_login is not None:
        # The user's row comes before the chat's, as in every write that stores a user's id.
        viewers = await ports.access().viewers(session, actor)
        user_id = await ports.people().find_user(session, viewers, user_id=data.user_id, login=data.user_login)
        if user_id is not None:
            await ports.people().lock_users(session, {user_id})
    speaker = await _speakers.map(session, chat, speaker_id, SpeakerMappingIn(**data.model_dump()), actor)
    await session.refresh(speaker)
    return await _person_out(session, chat, speaker, actor)


async def _person_out(session: AsyncSession, chat: Conversation, speaker: Speaker, reader: User) -> ChatPersonOut:
    written = _written(Passage.speaker_id == speaker.id)
    count, first, last = (
        await session.execute(select(written.c.count, written.c.first, written.c.last))
    ).one_or_none() or (0, None, None)
    return (await _people_out(session, chat, reader, [(speaker, count, first, last)]))[0]


def _written(which: Any) -> Any:
    """Per speaker: how many messages, and the numbers of the first and the last."""
    return (
        select(
            Passage.speaker_id,
            func.count().label("count"),
            func.min(Passage.number).label("first"),
            func.max(Passage.number).label("last"),
        )
        .where(Passage.kind == KIND_CHAT, which, Passage.speaker_id.is_not(None))
        .group_by(Passage.speaker_id)
        .subquery()
    )


async def _people_out(
    session: AsyncSession,
    chat: Conversation,
    reader: User,
    rows: Sequence[tuple[Speaker, int | None, int | None, int | None]],
) -> list[ChatPersonOut]:
    speakers = [speaker for speaker, *_numbers in rows]
    people = await people_of(session, reader, chat.project_id, speakers)
    roles = await speaker_roles(session, chat, speakers)
    accounts = await _accounts(session, chat, speakers)
    may_map = await access.may_write(session, reader, chat.project_id, access.MANAGE)
    suggested = await _suggestions(session, chat, reader, speakers, accounts) if may_map else {}
    heard = await _heard(session, [speaker.id for speaker, count, *_numbers in rows if count])
    out = []
    for speaker, count, first, last in rows:
        # What is known of the account now is not about whoever had it before.
        account = accounts.get(speaker.external_user_id or "") if speaker.retired_at is None else None
        named = _account_facts(account, speaker, may_map=may_map)
        known = speaker_out(speaker, count or 0, first, people)
        out.append(
            ChatPersonOut(
                **known.model_dump(exclude={"external"}),
                external=_named(known.external) if known.external is not None else None,
                external_user_id=speaker.external_user_id if may_map else None,
                role=roles[speaker.id],
                is_bot=speaker.is_bot,
                **named,
                last_passage_number=last,
                imported=bool(count) and speaker.id not in heard,
                ended_at=speaker.retired_at,
                joined_at=speaker.joined_at,
                left_at=speaker.left_at,
                suggestions=suggested.get(speaker.id, []),
            )
        )
    return out


def _account_facts(account: ChatIdentity | None, speaker: Speaker, *, may_map: bool) -> dict[str, Any]:
    """What the speaker's account adds; whether it asked not to be recorded, only to those who may map people."""
    if account is None:
        return {"username": None, "verified": False, "do_not_record": False if may_map else None}
    return {
        "username": account.username,
        "verified": account.user_id is not None and account.user_id == speaker.user_id,
        "do_not_record": account.do_not_record if may_map else None,
    }


async def _heard(session: AsyncSession, speaker_ids: Collection[int]) -> set[int]:
    """Those of the speakers of whom the source has sent a message."""
    if not speaker_ids:
        return set()
    return set(await session.scalars(select(Speaker.id).where(id_in(Speaker.id, speaker_ids), wrote_themselves())))


def _named(guest: ExternalParticipantOut) -> ExternalParticipantOut:
    """The guest without their e-mail address and organisation: those are the directory's, with its own permission."""
    return ExternalParticipantOut(id=guest.id, name=guest.name)


async def _accounts(session: AsyncSession, chat: Conversation, speakers: Sequence[Speaker]) -> dict[str, ChatIdentity]:
    """What is known of the speakers' accounts, by the accounts' ids."""
    wanted = {s.external_user_id for s in speakers if s.external_user_id is not None}
    if chat.source_id is None or not wanted:
        return {}
    rows = await session.scalars(
        select(ChatIdentity).where(ChatIdentity.source_id == chat.source_id, ChatIdentity.external_user_id.in_(wanted))
    )
    return {row.external_user_id: row for row in rows}


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------


async def _suggestions(
    session: AsyncSession,
    chat: Conversation,
    reader: User,
    speakers: Sequence[Speaker],
    accounts: dict[str, ChatIdentity],
) -> dict[int, list[SuggestionOut]]:
    """Who each speaker nobody mapped yet may be, by name; see the module docstring."""
    names = {
        s.id: _names_of(s, accounts.get(s.external_user_id or ""))
        for s in speakers
        if s.mapped_by is None and not s.is_bot
    }
    wanted = set().union(*names.values())
    if not wanted:
        return {}
    candidates = await _candidates(session, chat, reader, wanted)
    people = ports.people()
    users = await people.people_out(session, reader, {c.key[1] for c in candidates if c.key[0] == "user"})
    guests = await people.externals_out(session, {c.key[1] for c in candidates if c.key[0] == "external"})

    def _out(candidate: Candidate) -> SuggestionOut:
        kind, person_id = candidate.key
        if kind == "user":
            return SuggestionOut(user=users[person_id])
        return SuggestionOut(external=_named(guests[person_id]))

    return {
        sid: [_out(c) for c in candidates if _is_called(c, called)][:MAX_SUGGESTIONS] for sid, called in names.items()
    }


def _names_of(speaker: Speaker, account: ChatIdentity | None) -> set[str]:
    username = account.username if account is not None else None
    return {speaker.label_normalized} | ({normalize_label(username)} if username else set())


def _is_called(candidate: Candidate, names: Collection[str]) -> bool:
    return any(normalize_label(name) in names for name in (candidate.name, candidate.login) if name)


async def _candidates(session: AsyncSession, chat: Conversation, reader: User, names: set[str]) -> list[Candidate]:
    """The users, then the external participants, called one of *names* whom every viewer may see."""
    viewers = await ports.access().viewers(session, reader)
    # The members' ids first: core's users and the chat's members are never joined in one statement.
    member_ids = set(
        await session.scalars(select(ConversationMember.user_id).where(ConversationMember.conversation_id == chat.id))
    )
    people = ports.people()
    users = await people.user_candidates(
        session, chat.project_id, viewers, names, lambda user_id: id_in(user_id, member_ids)
    )
    guests = await people.external_candidates(
        session,
        chat.project_id,
        viewers,
        lambda _person_id: false(),
        names=names,
        hold=False,
    )
    return [*users, *guests]
