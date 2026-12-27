"""The one visibility clause of conversations, rule by rule, and its equality with the meetings' rule.

Privacy: three readers who are no administrators (a member of the chat, a
project member who is not in it, a member of another project).
"""

from __future__ import annotations

import itertools

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access
from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.conversations.services.orphan_sweep import sweep
from specivo.core.exceptions import ValidationError
from specivo.models.meeting import Meeting, MeetingParticipant
from specivo.models.project import EnabledModule
from specivo.models.role import ROLE_SYSTEM_KEY_CONVERSATION_BOT, Role
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.meeting_conversation import sync_access
from specivo.services.meeting_visibility import reader_ids, visible_meetings_clause
from specivo.services.permission_service import clear_role_cache
from specivo.services.repository_git_membership import merge_role
from specivo.testing.factories.meeting import add_meeting
from specivo.web.pages.projects import _settings_integrations
from tests.integration.chat_world import build_chat_world
from tests.integration.meeting_world import World

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

READERS = (
    "author",
    "participant",
    "member",
    "manager",
    "admin",
    "issues_only",
    "outsider",
    "scoped",
    "deleter",
    "other_member",
    "agent",
    "agent_for_author",
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_chat_world(db_session, "CVA")


async def _chat(
    db: AsyncSession, world: World, number: int, who: str | None, permitted: str, *members: str
) -> Conversation:
    row = Conversation(
        kind="chat",
        project_id=world.project.id,
        number=number,
        title="Chat",
        access=permitted,
        author_id=world.user(who).id if who else None,
    )
    db.add(row)
    await db.flush()
    db.add_all(
        ConversationMember(conversation_id=row.id, user_id=world.user(m).id, role="member", origin="person")
        for m in members
    )
    await db.flush()
    return row


async def _readers(db: AsyncSession, world: World, row: Conversation) -> set[str]:
    return {name for name in READERS if await access.is_visible(db, row, world.user(name))}


async def test_a_members_chat_opens_for_members_author_and_administrators(
    db_session: AsyncSession, world: World
) -> None:
    row = await _chat(db_session, world, 1, "author", "members", "participant", "issues_only", "other_member")
    # Members without view_conversations here (issues_only) or outside the project (other_member) stay out,
    # and so does the project manager, who holds every permission of the project.
    assert await _readers(db_session, world, row) == {"author", "participant", "admin"}
    assert await access.reader_ids(db_session, row) >= {world.user(n).id for n in ("author", "participant", "admin")}
    hidden = {world.user(n).id for n in ("manager", "member", "issues_only", "other_member", "outsider")}
    assert not await access.reader_ids(db_session, row) & hidden


async def test_a_project_chat_opens_for_everyone_with_the_permission(db_session: AsyncSession, world: World) -> None:
    row = await _chat(db_session, world, 1, None, "project")
    assert await _readers(db_session, world, row) == {
        *("author", "participant", "member", "manager", "admin", "scoped", "deleter", "agent", "agent_for_author")
    }


async def test_a_chat_without_an_author_is_not_opened_by_that(db_session: AsyncSession, world: World) -> None:
    row = await _chat(db_session, world, 1, None, "members", "participant")
    assert await _readers(db_session, world, row) == {"participant", "admin"}
    clause = await access.visible_conversations_clause(db_session, world.user("member"))
    # Two-valued: the negation finds what the clause does not.
    assert await db_session.scalar(select(Conversation.id).where(Conversation.id == row.id, ~clause)) == row.id


async def test_the_module_binds_administrators_too(db_session: AsyncSession, world: World) -> None:
    row = await _chat(db_session, world, 1, "author", "project")
    module = await db_session.scalar(
        select(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "conversations")
    )
    await db_session.delete(module)
    await db_session.flush()
    clear_role_cache(db_session)
    assert await _readers(db_session, world, row) == set()
    assert await access.reader_ids(db_session, row) == set()


async def test_a_project_limited_key_opens_no_chat_of_another_project(db_session: AsyncSession, world: World) -> None:
    row = await _chat(db_session, world, 1, "scoped", "project")
    for name in ("scoped", "admin"):
        with bound_scope(ProjectScope(project_ids=frozenset({world.other.id}))):
            assert not await access.is_visible(db_session, row, world.user(name))
        with bound_scope(ProjectScope(project_ids=frozenset({world.project.id}))):
            assert await access.is_visible(db_session, row, world.user(name))


async def test_an_agent_opens_what_its_person_opens_too(db_session: AsyncSession, world: World) -> None:
    both = await _chat(db_session, world, 1, None, "members", "agent", "member")
    agent_only = await _chat(db_session, world, 2, None, "members", "agent")
    person_only = await _chat(db_session, world, 3, None, "members", "member")
    ids = {both.id, agent_only.id, person_only.id}
    agent, person = world.user("agent"), world.user("member")

    def _as(person_id: int | None) -> ActingPrincipal:
        return ActingPrincipal(actor_id=agent.id, api_key_id=1, on_behalf_of_id=person_id)

    with acting_principal.bound(_as(person.id)):
        assert await access.visible_ids(db_session, agent, ids) == {both.id}
    with acting_principal.autonomous():
        assert await access.visible_ids(db_session, agent, ids) == {both.id, agent_only.id}
    person.status = "locked"
    await db_session.flush()
    with acting_principal.bound(_as(person.id)):
        assert await access.visible_ids(db_session, agent, ids) == set()


async def test_a_meetings_conversation_opens_exactly_when_the_meeting_does(
    db_session: AsyncSession, world: World
) -> None:
    """Every reader, visibility, author and roster: the clause over conversations equals the one over meetings."""
    rosters = [(), ("participant",), ("member", "agent"), ("issues_only", "other_member"), ("manager", "deleter")]
    cases = itertools.product(("project", "participants"), ("author", "agent", None), rosters)
    meetings: list[Meeting] = []
    for number, (visibility, author, roster) in enumerate(cases, start=1):
        meeting = await add_meeting(
            db_session,
            project_id=world.project.id,
            number=number,
            visibility=visibility,
            author_id=world.user(author).id if author else None,
        )
        db_session.add_all(MeetingParticipant(meeting_id=meeting.id, user_id=world.user(n).id) for n in roster)
        await db_session.flush()
        await sync_access(db_session, meeting)
        meetings.append(meeting)
    # A chat of the same project never comes along with a question about meetings.
    await _chat(db_session, world, 1, "author", "project")

    async def _compare(name: str) -> tuple[int, int]:
        user = world.user(name)
        seen = set(
            await db_session.scalars(
                select(Meeting.conversation_id).where(await visible_meetings_clause(db_session, user))
            )
        )
        clause = await access.visible_conversations_clause(db_session, user, kinds=("meeting",))
        assert set(await db_session.scalars(select(Conversation.id).where(clause))) == seen, name
        return len(seen), len(meetings)

    partly = set()
    for name in READERS:
        few, every = await _compare(name)
        if 0 < few < every:
            partly.add(name)
    assert {"author", "participant", "manager"} <= partly  # the cases tell readers apart
    for person in ("member", "outsider", "author"):
        principal = ActingPrincipal(
            actor_id=world.user("agent").id, api_key_id=1, on_behalf_of_id=world.user(person).id
        )
        with acting_principal.bound(principal):
            await _compare("agent")
    with bound_scope(ProjectScope(project_ids=frozenset({world.other.id}))):
        assert (await _compare("admin"))[0] == 0
    for meeting in meetings:
        row = await db_session.get(Conversation, meeting.conversation_id)
        assert row is not None
        assert await access.reader_ids(db_session, row) == await reader_ids(db_session, meeting)


async def test_the_orphan_sweep_leaves_a_chat_alone(db_session: AsyncSession, world: World) -> None:
    row = await _chat(db_session, world, 1, "author", "members", "participant")
    assert [f for f in await sweep(db_session) if f.conversation_id == row.id] == []
    assert await _readers(db_session, world, row) == {"author", "participant", "admin"}


async def test_the_bot_role_is_not_offered_for_merge_automation(db_session: AsyncSession, world: World) -> None:
    bot = await db_session.scalar(select(Role).where(Role.system_key == ROLE_SYSTEM_KEY_CONVERSATION_BOT))
    assert bot is not None
    with pytest.raises(ValidationError):
        await merge_role(db_session, world.project.id, bot.id)
    shown = await _settings_integrations(db_session, world.project, world.user("admin"))
    offered = {role["id"] for role in shown["automation_roles"]}
    assert offered and bot.id not in offered
