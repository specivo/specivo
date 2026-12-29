"""What the pages of a project's chats read and write beyond one call of the conversations facade.

- **The list**: the chats a reader may open, each with its source and how many
  requests of clients wait in it.
- **Messages**: a window of them with the items they are linked to.
- **People**: the suggestions of the "who is this" field. As on the speaker
  screen of a meeting (:mod:`specivo.services.meeting_speaker_pages`), whose
  tokens it posts: ``u:<id>`` a user, ``x:<id>`` a guest of the project,
  ``n:<name>`` a new one, ``none`` nobody.
- **Members**: one change of the list (add, remove, another role). The
  service replaces the whole list, so each change is made to the list as it
  was read and sent with the version it was read at.

The caller has checked that the reader may open the chat, and holds the
permission of a write; the services check both again under the chat's lock.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.conversations.schemas.chat_people import AccountSourceOut, ChatPersonIn, ChatPersonOut
from specivo.conversations.schemas.conversation import ConversationListItem, MemberIn, MemberOut, MembersReplace
from specivo.core.account_status import may_use_api_key
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.user import User
from specivo.schemas.chat_request import ChatLinkOut
from specivo.services import chat_links
from specivo.services.meeting_speaker_pages import PersonChoice, mapping_from_token, project_people
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project

#: Messages of one window.
PAGE_SIZE = 50
#: The most messages redrawn by one call.
REDRAW_LIMIT = 20
#: People of one page of the People tab, and of the panel beside the messages.
PEOPLE_PAGE = 50
PEOPLE_PANEL = 12

type MemberOp = Literal["add", "remove", "role"]

_chats = conversations.ConversationService()
_projects = ProjectService()


@dataclass(frozen=True, slots=True)
class ChatRow:
    """One chat of the list."""

    chat: ConversationListItem
    source: AccountSourceOut | None
    open_requests: int


@dataclass(frozen=True, slots=True)
class Messages:
    """A window of messages and the links of each, by the message's number."""

    window: conversations.MessageWindow
    links: dict[int, list[ChatLinkOut]]


async def list_rows(
    session: AsyncSession,
    project: Project,
    reader: User,
    filters: conversations.ConversationFilters,
    offset: int,
    limit: int,
) -> tuple[list[ChatRow], int]:
    """A page of the chats *reader* may open, latest activity first, and how many match."""
    chats, total = await _chats.list_for_reader(session, project.id, reader, filters, offset, limit)
    items = await _chats.items_out(session, project.key, chats, reader)
    sources = await conversations.chat_facts.sources_of(session, chats)
    waiting = await conversations.chat_request_list.open_counts(session, [chat.id for chat in chats])
    return [
        ChatRow(item, sources.get(chat.id), waiting.get(chat.id, 0)) for chat, item in zip(chats, items, strict=True)
    ], total


async def connectable_sources(session: AsyncSession, project: Project) -> list[AccountSourceOut]:
    """The sources whose bot may send messages to *project*: only through these can a chat be connected.

    The names of the others are for administrators.
    """
    active = await conversations.chat_facts.active_sources(session)
    bots = {
        user.id: user
        for user in await session.scalars(select(User).where(id_in(User.id, {account for _s, account in active})))
    }
    allowed = {
        account
        for account, bot in bots.items()
        if may_use_api_key(bot) and await check_permission(bot, project.id, Permission.INGEST_CONVERSATIONS, session)
    }
    return [source for source, account in active if account in allowed]


async def messages(
    session: AsyncSession, chat: conversations.Conversation, reader: User, ask: conversations.WindowAsk
) -> Messages:
    window = await conversations.read_window(session, chat, reader, ask)
    links = await chat_links.list_for_messages(session, chat, [m.number for m in window.items], reader)
    return Messages(window, links)


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


async def map_person(
    session: AsyncSession, chat: conversations.Conversation, speaker_id: int, token: str, actor: User
) -> ChatPersonOut:
    """Say who the speaker is with the token of a suggestion; 422 for a malformed one."""
    named = mapping_from_token(token).model_dump(exclude={"add_participant"})
    return await conversations.chat_people.map_person(session, chat, speaker_id, ChatPersonIn(**named), actor)


async def people_choices(
    session: AsyncSession, project: Project, reader: User, q: str, offset: int, limit: int
) -> list[PersonChoice]:
    """A page of the suggestions for *q*: members, guests, and on the first page a new guest of that name."""
    return await project_people(session, project, reader, q, offset, limit)


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


async def change_member(
    session: AsyncSession,
    chat: conversations.Conversation,
    members: Sequence[MemberOut],
    op: MemberOp,
    wanted: MemberIn,
    lock_version: int,
    actor: User,
) -> None:
    """Make one change to *members*, the list as *actor* read it at *lock_version*.

    Somebody shown as "Someone" has no id and cannot be named; the service keeps them.
    """
    now = {m.user.id: m.role for m in members if m.user.id is not None}
    if op == "add" and wanted.user_id in now:
        raise ValidationError(_("This person is a member already"), field="user_id")
    if op == "remove":
        now.pop(wanted.user_id, None)
    else:
        now[wanted.user_id] = wanted.role
    listed = [MemberIn(user_id=user_id, role=role) for user_id, role in now.items()]
    await _chats.replace_members(session, chat, MembersReplace(members=listed, lock_version=lock_version), actor)


async def member_choice(session: AsyncSession, project: Project, user_id: int) -> dict[str, object] | None:
    """Somebody chosen for the chat, to show the choice again; None unless they are among the project's people."""
    user = await session.get(User, user_id)
    if user is None:
        return None
    found = await _projects.search_assignable_users(session, project, user.login, offset=0, limit=50, people_only=True)
    if user.id not in {one.id for one in found}:
        return None
    return {"id": user.id, "name": user.display_name or user.login, "note": ""}


async def member_choices(
    session: AsyncSession, project: Project, chat: conversations.Conversation, q: str, offset: int, limit: int
) -> list[User]:
    """People of the project who are no members of the chat yet, by name."""
    taken = await conversations.members(session, chat.id)
    found = await _projects.search_assignable_users(
        session, project, q, offset=0, limit=offset + limit + len(taken), people_only=True
    )
    return [user for user in found if user.id not in taken][offset : offset + limit]
