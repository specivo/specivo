"""The people of a chat: impersonation, mapping by hand, what a project remembers, and who sees whom.

The impostor always has the colleague's exact display name and login. Every
reader is no administrator. Suggestions are checked with a namesake the
reader may not see in the data.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.identity import ChatIdentity, IdentityMemory
from specivo.models.auth import ApiKey
from specivo.models.meeting import ExternalParticipant
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.chat_people_world import (
    CLIENT,
    SECOND_CHAT,
    STAFF,
    link,
    map_to,
    members,
    opens,
    people,
    people_url,
    speaker_of,
    speakers_of,
    start,
    write,
)
from tests.integration.ingest_world import build_ingest_world, chat_url, connect, conversation_of, message
from tests.integration.meeting_world import World, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    return await build_ingest_world(db_session, "CPE")


def _guests(world: World) -> str:
    return f"/api/v1/projects/{world.project.key}/external-participants/"


async def _names(client: AsyncClient, world: World, who: str) -> set[str]:
    resp = await call(client, world, who, "GET", _guests(world))
    assert resp.status_code == 200, resp.text
    return {i["name"] for i in resp.json()["items"]}


# ---------------------------------------------------------------------------
# Who somebody is
# ---------------------------------------------------------------------------


async def test_a_colleagues_name_and_login_make_nobody_staff(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    colleague = world.user("member")
    same = {"name": colleague.display_name, "username": colleague.login}
    await link(client, world, source, STAFF, "member")
    await write(client, world, source, STAFF, "1", **same)
    await write(client, world, source, CLIENT, "2", minute=1, **same)

    shown = await people(client, db_session, world, source)
    assert [(shown[a]["name"], shown[a]["label"], shown[a]["username"]) for a in (STAFF, CLIENT)] == [
        (colleague.display_name, colleague.display_name, colleague.login)
    ] * 2
    assert [(shown[a]["role"], shown[a]["verified"]) for a in (STAFF, CLIENT)] == [("staff", True), ("client", False)]
    impostor = await speaker_of(db_session, source, CLIENT)
    assert (impostor.user_id, impostor.external_participant_id, impostor.mapped_by) == (None, None, None)
    assert set(await members(db_session, source)) == {world.user("author").id, colleague.id}
    # The name is a hint for whoever maps, no more.
    assert [s["user"]["id"] for s in shown[CLIENT]["suggestions"]] == [colleague.id]


async def test_a_new_name_is_shown_in_whatever_order_it_comes(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1", name="Dana Wong", username="dana", minute=5)
    await write(client, world, source, CLIENT, "2", name="Dana Older", username="older", minute=1)
    shown = (await people(client, db_session, world, source))[CLIENT]
    assert (shown["label"], shown["username"], shown["passage_count"]) == ("Dana Wong", "dana", 2)
    assert (await map_to(client, db_session, world, source, CLIENT, external_name="D. Wong")).status_code == 200
    await write(client, world, source, CLIENT, "3", name="Dana Moon", minute=9)
    shown = (await people(client, db_session, world, source))[CLIENT]
    assert (shown["label"], shown["username"], shown["name"]) == ("Dana Moon", "dana", "D. Wong")
    assert (shown["sample_passage_number"], shown["last_passage_number"]) == (1, 3)
    row = await db_session.scalar(select(ChatIdentity).where(ChatIdentity.external_user_id == CLIENT))
    assert row is not None and (row.last_seen_at - row.first_seen_at).total_seconds() == 8 * 60


async def test_a_bad_event_leaves_no_account(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await start(client, db_session, world)
    lost = {"sender": {"external_user_id": "900", "display_name": "Lost"}, "text": "x" * 5, "version": -1}
    body = {"events": [message("1"), message("2", **lost)]}
    resp = await call(client, world, "bot", "POST", chat_url(source, "events/"), json=body)
    assert [r["result"] for r in resp.json()["results"]] == ["stored", "invalid"]
    assert list(await db_session.scalars(select(ChatIdentity.external_user_id))) == [CLIENT]


# ---------------------------------------------------------------------------
# Mapping by hand
# ---------------------------------------------------------------------------


async def test_mapping_to_a_user_makes_staff_and_lets_nobody_in(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    member = world.user("member")
    resp = await map_to(client, db_session, world, source, STAFF, user_login=member.login.upper())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["user"]["id"], body["role"], body["verified"], body["mapped_by"]) == (
        member.id,
        "staff",
        False,
        "person",
    )
    assert set(await members(db_session, source)) == {world.user("author").id}
    assert await opens(client, db_session, world, source, "member") == 404
    # Not a member of this project: a client for the rules.
    assert (await map_to(client, db_session, world, source, STAFF, user_id=world.user("other_member").id)).json()[
        "role"
    ] == "client"
    # Nobody: a decision, so nothing maps it again.
    assert (await map_to(client, db_session, world, source, STAFF)).json()["mapped_by"] == "person"
    await write(client, world, source, STAFF, "2", minute=1)
    assert (await speaker_of(db_session, source, STAFF)).mapped_by == "person"

    rows = list(
        await db_session.scalars(
            select(SecurityAuditLog)
            .where(SecurityAuditLog.event_type == "conversation_speaker_mapped")
            .order_by(SecurityAuditLog.id)
        )
    )
    assert [r.details["target"] for r in rows] == ["user", "user", "none"]
    assert rows[0].details["target_id"] == member.id and STAFF not in str(rows[0].details)


async def test_who_may_map(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1")
    await link(client, world, source, STAFF, "member")
    await write(client, world, source, STAFF, "2")
    url = await people_url(db_session, world, source)
    speaker = await speaker_of(db_session, source, CLIENT)
    for who in ("participant", "manager", "other_member", "outsider", "issues_only"):
        for resp in (
            await call(client, world, who, "GET", url),
            await call(client, world, who, "PATCH", f"{url}{speaker.id}/", json={}),
        ):
            assert resp.status_code == 404 and "Dana" not in resp.text, who
    # A member without the right reads the people, without the accounts' ids and suggestions, and maps nobody.
    seen = await call(client, world, "member", "GET", url)
    assert seen.status_code == 200 and "Dana Wong" in seen.text
    assert {(p["external_user_id"], len(p["suggestions"])) for p in seen.json()["items"]} == {(None, 0)}
    assert (await call(client, world, "member", "PATCH", f"{url}{speaker.id}/", json={})).status_code == 403
    # A speaker of another chat is not one of this chat.
    await connect(client, world, source, chat_id=SECOND_CHAT)
    await write(client, world, source, CLIENT, "1", chat_id=SECOND_CHAT)
    other = await speaker_of(db_session, source, CLIENT, SECOND_CHAT)
    assert (await call(client, world, "author", "PATCH", f"{url}{other.id}/", json={})).status_code == 404
    for body in ({"add_participant": True}, {"user_id": 1, "external_name": "A"}, {"user_id": 2_000_000_000}):
        resp = await call(client, world, "author", "PATCH", f"{url}{speaker.id}/", json=body)
        assert resp.status_code == 422, body


@pytest.mark.parametrize(
    ("who", "status", "kind"),
    [("author", 200, "person"), ("agent_for_author", 200, "agent"), ("agent", 404, None), ("solo", 200, "agent")],
)
async def test_on_whose_behalf_a_mapping_was_made(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, status: int, kind: str | None
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1")
    if who == "solo":  # the agent itself, for nobody
        agent = world.user("agent")
        agent.works_for_id = None
        await db_session.commit()
        world.users["solo"], world.keys["solo"] = agent, world.keys["agent"]
    row = await conversation_of(db_session, source)
    assert row is not None
    body = {
        "members": [{"user_id": world.user("author").id, "role": "owner"}]
        + [{"user_id": world.user(a).id} for a in ("agent", "agent_for_author")],
        "lock_version": row.lock_version,
    }
    url = (await people_url(db_session, world, source)).replace("people/", "members/")
    assert (await call(client, world, "author", "PUT", url, json=body)).status_code == 200

    await forget_audit_throttle()
    resp = await map_to(client, db_session, world, source, CLIENT, who=who, external_name="Dana Wong")
    assert resp.status_code == status, resp.text
    speaker = await speaker_of(db_session, source, CLIENT)
    actor = world.user(who).id
    key = await db_session.scalar(select(ApiKey.id).where(ApiKey.user_id == actor))
    if kind is None:
        assert speaker.mapped_by is None and "Dana" not in resp.text
        refused = await db_session.scalar(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == actor
            )
        )
        assert refused is not None and refused.permission == "manage_conversations"
        return
    behalf = world.user("author").id if who == "agent_for_author" else None
    assert (speaker.mapped_by, speaker.mapped_by_id, speaker.mapped_via_api_key_id) == (kind, actor, key)
    assert speaker.mapped_on_behalf_of_id == behalf


# ---------------------------------------------------------------------------
# What a project remembers
# ---------------------------------------------------------------------------


async def test_a_mapping_to_a_guest_is_remembered_in_the_project_only(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1")
    mapped = await map_to(client, db_session, world, source, CLIENT, external_name="Dana Wong")
    guest = mapped.json()["external"]["id"]
    assert mapped.json()["role"] == "client"

    await connect(client, world, source, chat_id=SECOND_CHAT)
    await write(client, world, source, CLIENT, "1", chat_id=SECOND_CHAT, name="Another Name")
    await write(client, world, source, "502", "2", chat_id=SECOND_CHAT, name="Dana Wong")  # the same name
    known = await speaker_of(db_session, source, CLIENT, SECOND_CHAT)
    assert (known.external_participant_id, known.mapped_by, known.mapped_by_id) == (guest, "auto", None)
    assert (await speaker_of(db_session, source, "502", SECOND_CHAT)).mapped_by is None

    # The other project has a chat of the same source and knows nothing.
    bot = world.user("bot")
    role = await db_session.scalar(select(Role).where(Role.name == "CPE Bot"))
    from tests.integration.meeting_world import join

    await join(db_session, bot, world.other, role)
    await db_session.commit()
    codes = f"/api/v1/projects/{world.other.key}/conversations/connect-codes/"
    code = (await call(client, world, "other_member", "POST", codes, json={})).json()["code"]
    resp = await call(client, world, "bot", "PUT", chat_url(source, chat_id="-9"), json={"connect_code": code})
    assert resp.status_code == 201, resp.text
    await write(client, world, source, CLIENT, "1", chat_id="-9")
    assert (await speaker_of(db_session, source, CLIENT, "-9")).mapped_by is None

    # Mapped to a user or to nobody, the project no longer says it is the guest.
    assert (await map_to(client, db_session, world, source, CLIENT, user_id=world.user("member").id)).status_code == 200
    await connect(client, world, source, chat_id="-4")
    await write(client, world, source, CLIENT, "1", chat_id="-4")
    assert (await speaker_of(db_session, source, CLIENT, "-4")).mapped_by is None


async def test_a_link_comes_before_the_memory(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    await map_to(client, db_session, world, source, STAFF, external_name="Dana Wong")
    await connect(client, world, source, chat_id=SECOND_CHAT)
    await write(client, world, source, STAFF, "1", chat_id=SECOND_CHAT)
    guest = (await speaker_of(db_session, source, STAFF, SECOND_CHAT)).external_participant_id
    assert guest is not None
    await link(client, world, source, STAFF, "member")
    await write(client, world, source, STAFF, "2", chat_id=SECOND_CHAT, now=True)
    found = await speakers_of(db_session, source, STAFF, SECOND_CHAT)
    member = world.user("member").id
    assert [(s.user_id, s.external_participant_id) for s in found] == [(None, guest), (member, None)]
    await connect(client, world, source, chat_id="-4")
    await write(client, world, source, STAFF, "1", chat_id="-4")
    assert (await speaker_of(db_session, source, STAFF, "-4")).user_id == member


# ---------------------------------------------------------------------------
# Who sees whom
# ---------------------------------------------------------------------------


async def test_a_guest_only_a_closed_chat_names_is_hidden_and_goes_with_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1")
    made = await map_to(client, db_session, world, source, CLIENT, external_name="Dana Wong")
    guest = made.json()["external"]["id"]
    assert "Dana Wong" in await _names(client, world, "author")
    assert "Dana Wong" not in await _names(client, world, "manager")  # not a member of the chat
    renamed = await call(client, world, "manager", "PATCH", f"{_guests(world)}{guest}/", json={"name": "Else"})
    assert renamed.status_code == 404
    in_use = await call(client, world, "author", "DELETE", f"{_guests(world)}{guest}/")
    assert (in_use.status_code, in_use.json()["errors"][0]["code"]) == (409, "external_participant_in_use")

    # Mapped to somebody else: nothing names Dana any more, so she is not left for everybody to see.
    await map_to(client, db_session, world, source, CLIENT, external_name="Kai Moon")
    assert await db_session.scalar(select(ExternalParticipant.id).where(ExternalParticipant.id == guest)) is None
    row = await conversation_of(db_session, source)
    assert row is not None
    url = f"/api/v1/projects/{world.project.key}/conversations/chat/{row.number}/"
    assert (await call(client, world, "admin", "DELETE", url)).status_code == 204
    assert await db_session.scalar(select(func.count()).select_from(IdentityMemory)) == 0
    assert await db_session.scalar(select(ExternalParticipant.id).where(ExternalParticipant.name == "Kai Moon")) is None


async def test_a_guest_another_chat_names_stays(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1")
    await map_to(client, db_session, world, source, CLIENT, external_name="Dana Wong")
    await connect(client, world, source, chat_id=SECOND_CHAT, access="project")
    await write(client, world, source, CLIENT, "1", chat_id=SECOND_CHAT)
    # Known from a closed chat only: no machine shows them to the whole project, a person may.
    assert (await speaker_of(db_session, source, CLIENT, SECOND_CHAT)).mapped_by is None
    assert "Dana Wong" not in await _names(client, world, "manager")
    await map_to(client, db_session, world, source, CLIENT, chat_id=SECOND_CHAT, external_name="Dana Wong")
    await connect(client, world, source, chat_id="-5", access="project")
    await write(client, world, source, CLIENT, "1", chat_id="-5")
    assert (await speaker_of(db_session, source, CLIENT, "-5")).mapped_by == "auto"
    assert "Dana Wong" in await _names(client, world, "manager")  # the second chat is open to the project
    await map_to(client, db_session, world, source, CLIENT)
    assert "Dana Wong" in await _names(client, world, "manager")


async def test_suggestions_name_only_whom_the_mapper_may_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Three people are called the same: a colleague, a hidden colleague and a guest of a closed chat."""
    role = await db_session.scalar(select(Role).where(Role.name == "CPE Editor"))
    assert role is not None
    role.users_visibility = USERS_VISIBILITY_MEMBERS
    for who in ("member", "outsider", "participant"):
        world.user(who).display_name = "Dana Wong"
    await db_session.commit()
    source = await start(client, db_session, world)
    # A guest of that name in a chat of the deleter that the author may not open.
    await connect(client, world, source, chat_id=SECOND_CHAT)
    await write(client, world, source, "888", "1", chat_id=SECOND_CHAT)
    await map_to(client, db_session, world, source, "888", chat_id=SECOND_CHAT, external_name="Dana Wong")
    hidden = await conversation_of(db_session, source, SECOND_CHAT)
    assert hidden is not None
    url = f"/api/v1/projects/{world.project.key}/conversations/chat/{hidden.number}/members/"
    only = {"members": [{"user_id": world.user("deleter").id, "role": "owner"}], "lock_version": hidden.lock_version}
    assert (await call(client, world, "admin", "PUT", url, json=only)).status_code == 200
    await db_session.refresh(hidden)
    hidden.author_id = world.user("deleter").id
    await db_session.commit()

    await write(client, world, source, CLIENT, "1", name="dana  WONG")
    shown = (await people(client, db_session, world, source))[CLIENT]
    assert {s["user"]["id"] for s in shown["suggestions"] if s["user"]} == {
        world.user("member").id,
        world.user("participant").id,
    }
    assert [s for s in shown["suggestions"] if s["external"]] == []


async def test_an_agent_gets_no_suggestion_its_person_may_not_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    # The agent's role lists everybody, its person's only members of their projects; a namesake is in the chat only.
    author_role = Role(
        name="CPE Narrow",
        permissions=["view_conversations", "manage_conversations"],
        builtin=0,
        issues_visibility="own",
        users_visibility=USERS_VISIBILITY_MEMBERS,
    )
    db_session.add(author_role)
    await db_session.flush()
    from specivo.models.member import Member, MemberRole

    membership = await db_session.scalar(
        select(Member.id).where(Member.user_id == world.user("author").id, Member.project_id == world.project.id)
    )
    for row in await db_session.scalars(select(MemberRole).where(MemberRole.member_id == membership)):
        await db_session.delete(row)
    db_session.add(MemberRole(member_id=membership, role_id=author_role.id))
    world.user("outsider").display_name = "Dana Wong"
    await db_session.commit()
    row = await conversation_of(db_session, source)
    assert row is not None
    ids = [world.user(w).id for w in ("agent_for_author", "outsider", "agent")]
    body = {
        "members": [{"user_id": world.user("author").id, "role": "owner"}, *({"user_id": i} for i in ids)],
        "lock_version": row.lock_version,
    }
    url = (await people_url(db_session, world, source)).replace("people/", "members/")
    assert (await call(client, world, "admin", "PUT", url, json=body)).status_code == 200
    await write(client, world, source, CLIENT, "1", name="Dana Wong")
    alone = world.user("agent")
    alone.works_for_id = None
    await db_session.commit()

    assert len((await people(client, db_session, world, source, "agent"))[CLIENT]["suggestions"]) == 1
    assert (await people(client, db_session, world, source, "agent_for_author"))[CLIENT]["suggestions"] == []


async def test_an_agent_gets_no_hints_its_person_may_not_use(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent may map, the member it works for may only read: it sees what a reader sees."""
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1", name=world.user("participant").display_name)
    row = await conversation_of(db_session, source)
    assert row is not None
    body = {
        "members": [
            {"user_id": world.user("author").id, "role": "owner"},
            *({"user_id": world.user(w).id} for w in ("agent", "member")),
        ],
        "lock_version": row.lock_version,
    }
    url = await people_url(db_session, world, source)
    members_url = url.replace("people/", "members/")
    assert (await call(client, world, "author", "PUT", members_url, json=body)).status_code == 200
    [seen] = (await call(client, world, "agent", "GET", url)).json()["items"]
    assert (seen["external_user_id"], seen["suggestions"]) == (None, [])
    [seen] = (await call(client, world, "author", "GET", url)).json()["items"]
    assert seen["external_user_id"] == CLIENT and len(seen["suggestions"]) == 1
    agent = world.user("agent")
    agent.works_for_id = None  # for nobody: its own right counts
    await db_session.commit()
    [seen] = (await call(client, world, "agent", "GET", url)).json()["items"]
    assert seen["external_user_id"] == CLIENT and len(seen["suggestions"]) == 1


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------


async def test_the_statements_do_not_grow_with_the_people(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)

    async def batch(first: int, count: int) -> int:
        events = [
            message(str(n), sender={"external_user_id": f"u{n}", "display_name": f"Name {n}"})
            for n in range(first, first + count)
        ]
        # The same messages again: the accounts are known and nothing is new.
        for _again in range(2):
            with recorded_statements(db_session) as statements:
                resp = await call(client, world, "bot", "POST", chat_url(source, "events/"), json={"events": events})
                assert resp.status_code == 200, resp.text
        return len([s for s in statements if "conv.identit" in s or "conv.speakers" in s])

    assert await batch(0, 2) == await batch(10, 8)
    url = await people_url(db_session, world, source)
    counts = []
    for limit in (2, 10):
        await call(client, world, "author", "GET", url, params={"limit": limit})
        with recorded_statements(db_session) as statements:
            listed = await call(client, world, "author", "GET", url, params={"limit": limit})
        assert len(listed.json()["items"]) == limit and listed.json()["total_count"] == 10
        counts.append(len(statements))
    assert counts[0] == counts[1]
