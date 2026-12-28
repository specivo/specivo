"""Who learns of a chat, on every route: codes, bodies, list totals; personal keys and agents.

Privacy: the title and a message must be absent from every body a reader
without the chat gets. The readers who may not open it are no
administrators: a project member who is not in it, the project manager
(``*``), a member of another project and one without the permission.

On behalf of: an agent for a member of the chat, for somebody who is not
(while the agent itself is a member), an autonomous one, and a person's own
key, on the list, read, update and members.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.models.project import EnabledModule
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_world import (
    TITLE,
    WORDS,
    add_message,
    build_chat_world,
    chat,
    chat_row,
    chats,
    create_chat,
)
from tests.integration.meeting_world import World, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

READS = ("", "passages/", f"passages/?q={WORDS[4:8]}", "revisions/", "redactions/")


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    """The whole module runs with no AI configured, and any call to one fails the test."""
    return await build_chat_world(db_session, "CVP")


async def _writes(client: AsyncClient, world: World, who: str, number: int, version: int) -> dict[str, Response]:
    me = {"members": [{"user_id": world.user(who).id, "role": "owner"}], "lock_version": version}
    out = {
        "patch": await call(
            client, world, who, "PATCH", chat(world, number), json={"title": "Mine", "lock_version": version}
        ),
        "members": await call(client, world, who, "PUT", chat(world, number, "members/"), json=me),
        "redact": await call(client, world, who, "POST", chat(world, number, "passages/1/redact/"), json={}),
        "delete": await call(client, world, who, "DELETE", chat(world, number)),
    }
    return out


async def _refusals(db: AsyncSession) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "on_behalf_of_refused")
        .order_by(SecurityAuditLog.id)
    )
    return list(rows)


@pytest.mark.serial
async def test_a_members_chat_does_not_exist_for_anyone_else(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world, members=["participant"])
    await create_chat(client, world, title="Open to all", access="project")
    row = await chat_row(db_session, world, made["number"])
    await add_message(db_session, row)

    totals = {}
    for who in ("author", "participant", "member", "manager", "issues_only", "other_member", "outsider"):
        listed = await call(client, world, who, "GET", chats(world))
        inside = who in ("author", "participant")
        if who in ("issues_only", "other_member", "outsider"):
            assert listed.status_code == 404
        else:
            totals[who] = listed.json()["total_count"]
            found = await call(client, world, who, "GET", f"{chats(world)}?q=harbour")
            assert found.json()["total_count"] == (1 if inside else 0)
        assert (TITLE in listed.text) is inside, who
        for tail in READS:
            resp = await call(client, world, who, "GET", chat(world, made["number"], tail))
            assert resp.status_code == (200 if inside else 404), (who, tail)
            if not inside:
                assert TITLE not in resp.text and WORDS not in resp.text, (who, tail)
                missing = await call(client, world, who, "GET", chat(world, 99, tail))
                assert (missing.status_code, missing.json()) == (404, resp.json()), (who, tail)
        if not inside:
            for name, resp in (await _writes(client, world, who, made["number"], made["lock_version"])).items():
                assert resp.status_code == 404, (who, name)
                assert TITLE not in resp.text and WORDS not in resp.text
    assert totals == {"author": 2, "participant": 2, "member": 1, "manager": 1}

    shown = await call(client, world, "participant", "GET", chat(world, made["number"], "passages/"))
    assert WORDS in shown.text
    await db_session.refresh(row)
    assert row.title == TITLE and row.lock_version == made["lock_version"]
    assert await _refusals(db_session) == []  # nobody here acts for anyone


async def test_reading_is_not_writing(client: AsyncClient, world: World) -> None:
    made = await create_chat(client, world, access="project")
    codes = {
        name: resp.status_code
        for name, resp in (await _writes(client, world, "member", made["number"], made["lock_version"])).items()
    }
    assert codes == {"patch": 403, "members": 403, "redact": 403, "delete": 403}
    assert (await call(client, world, "author", "DELETE", chat(world, made["number"]))).status_code == 403
    assert (await call(client, world, "member", "POST", chats(world), json={"title": "New"})).status_code == 403
    assert (await call(client, world, "deleter", "DELETE", chat(world, made["number"]))).status_code == 204
    assert (await call(client, world, "author", "GET", chat(world, made["number"]))).status_code == 404


async def test_with_the_module_off_nobody_gets_an_answer(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world, members=["admin"], access="project")
    module = await db_session.scalar(
        select(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "conversations")
    )
    await db_session.delete(module)
    await db_session.commit()
    for who in ("admin", "author", "manager"):
        for tail in READS:
            resp = await call(client, world, who, "GET", chat(world, made["number"], tail))
            assert resp.status_code == 404 and TITLE not in resp.text
        assert (await call(client, world, who, "GET", chats(world))).status_code == 404
        assert (await call(client, world, who, "POST", chats(world), json={"title": "New"})).status_code == 404
        for name, resp in (await _writes(client, world, who, made["number"], made["lock_version"])).items():
            assert resp.status_code == 404, (who, name)


async def test_a_project_limited_key_reaches_no_other_project(client: AsyncClient, world: World) -> None:
    made = await create_chat(client, world, members=["scoped"], access="project")
    for path in (chats(world), *(chat(world, made["number"], tail) for tail in READS)):
        resp = await call(client, world, "scoped", "GET", path)
        assert resp.status_code in (403, 404) and TITLE not in resp.text, path


async def test_a_member_the_reader_may_not_list_is_someone(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    role = await db_session.scalar(select(Role).where(Role.name == "CVP Viewer"))
    assert role is not None
    role.users_visibility = USERS_VISIBILITY_MEMBERS
    await db_session.commit()
    made = await create_chat(client, world, members=["participant", "other_member"])
    seen = await call(client, world, "participant", "GET", chat(world, made["number"]))
    assert [m["user"]["id"] for m in seen.json()["members"]] == [
        world.user("participant").id,
        None,
        world.user("author").id,
    ]
    assert "other_member" not in seen.text and "other member" not in seen.text
    assert seen.json()["member_count"] == 3


# ---------------------------------------------------------------------------
# On behalf of
# ---------------------------------------------------------------------------


async def _agent_case(
    client: AsyncClient, world: World, who: str, number: int, version: int
) -> tuple[int, dict[str, int]]:
    """``(list total, codes)`` of the list, the read, an update and a members change by *who*."""
    listed = await call(client, world, who, "GET", chats(world))
    read = await call(client, world, who, "GET", chat(world, number, "passages/"))
    patched = await call(
        client, world, who, "PATCH", chat(world, number), json={"status": "active", "lock_version": version}
    )
    keep = [{"user_id": world.user("author").id, "role": "owner"}]
    if who == "agent_for_author":
        keep.append({"user_id": world.user("agent_for_author").id})
    if who == "agent":
        keep.append({"user_id": world.user("agent").id})
    members = await call(
        client, world, who, "PUT", chat(world, number, "members/"), json={"members": keep, "lock_version": version}
    )
    for resp in (listed, read, patched, members):
        if resp.status_code == 404:
            assert TITLE not in resp.text and WORDS not in resp.text
    codes = {"read": read.status_code, "update": patched.status_code, "members": members.status_code}
    return listed.json()["total_count"], codes


@pytest.mark.serial
async def test_an_agent_for_a_non_member_gets_nothing_though_it_is_a_member(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent holds the permissions and is in the chat; its person may read conversations but is not."""
    made = await create_chat(client, world, members=["agent"])
    await add_message(db_session, await chat_row(db_session, world, made["number"]))
    await forget_audit_throttle()
    total, codes = await _agent_case(client, world, "agent", made["number"], made["lock_version"])
    assert (total, codes) == (0, {"read": 404, "update": 404, "members": 404})
    rows = await _refusals(db_session)
    # One row for the two writes (throttled), none for the reads; it does not say which chat.
    assert len(rows) == 1
    [row] = rows
    assert (row.user_id, row.project_id, row.permission) == (
        world.user("agent").id,
        world.project.id,
        "manage_conversations",
    )
    assert row.details["on_behalf_of"] == world.user("member").id
    assert row.resource_id is None and "number" not in row.details


async def test_a_person_without_the_view_permission_is_the_audited_reason(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The person is in the project and in the chat, but their role reads no conversations."""
    made = await create_chat(client, world, members=["agent", "issues_only"])
    world.user("agent").works_for_id = world.user("issues_only").id
    await db_session.commit()
    await forget_audit_throttle()
    read = await call(client, world, "agent", "GET", chat(world, made["number"]))
    assert (read.status_code, await _refusals(db_session)) == (404, [])
    writes = await _writes(client, world, "agent", made["number"], made["lock_version"])
    assert {r.status_code for r in writes.values()} == {404}
    rows = await _refusals(db_session)
    # "delete" is not the agent's own right, so it is not the person who stopped that one.
    assert [(r.permission, r.details["on_behalf_of"]) for r in rows] == [
        ("manage_conversations", world.user("issues_only").id)
    ]


async def test_an_agent_that_is_no_member_leaves_no_refusal(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world)
    await forget_audit_throttle()
    _total, codes = await _agent_case(client, world, "agent", made["number"], made["lock_version"])
    assert set(codes.values()) == {404}
    assert await _refusals(db_session) == []


async def test_an_agent_for_a_member_works_in_the_chat(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world, members=["agent_for_author"])
    total, codes = await _agent_case(client, world, "agent_for_author", made["number"], made["lock_version"])
    assert (total, codes) == (1, {"read": 200, "update": 200, "members": 200})


async def test_a_person_in_the_chat_does_not_let_the_agent_in(client: AsyncClient, world: World) -> None:
    made = await create_chat(client, world)  # the author is in it, their agent is not
    total, codes = await _agent_case(client, world, "agent_for_author", made["number"], made["lock_version"])
    assert (total, set(codes.values())) == (0, {404})


async def test_an_autonomous_agent_works_by_its_own_rights(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world, members=["agent"])
    hidden = await create_chat(client, world, title="Without the agent")
    agent = world.user("agent")
    agent.works_for_id = None
    await db_session.commit()
    total, codes = await _agent_case(client, world, "agent", made["number"], made["lock_version"])
    assert (total, codes) == (1, {"read": 200, "update": 200, "members": 200})
    assert (await call(client, world, "agent", "GET", chat(world, hidden["number"]))).status_code == 404


async def test_a_persons_own_key_reads_as_the_person(client: AsyncClient, world: World) -> None:
    made = await create_chat(client, world, members=["participant"])
    await create_chat(client, world, title="Not theirs")
    mine = await call(client, world, "participant", "GET", chats(world))
    assert [item["number"] for item in mine.json()["items"]] == [made["number"]]


async def test_an_agent_cannot_remove_its_person_or_shut_them_out(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """In a chat somebody else made, the agent's person is only a member."""
    made = await create_chat(client, world, "deleter", members=["author", "agent_for_author"])
    row = await chat_row(db_session, world, made["number"])
    await forget_audit_throttle()
    left = [{"user_id": world.user("deleter").id, "role": "owner"}, {"user_id": world.user("agent_for_author").id}]
    body = {"members": left, "lock_version": made["lock_version"]}
    resp = await call(client, world, "agent_for_author", "PUT", chat(world, made["number"], "members/"), json=body)
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "on_behalf_of_not_permitted")
    assert len(await _refusals(db_session)) == 1
    members = set(
        await db_session.scalars(select(ConversationMember.user_id).where(ConversationMember.conversation_id == row.id))
    )
    assert world.user("author").id in members
    # The person may leave by themselves.
    assert (
        await call(client, world, "author", "PUT", chat(world, made["number"], "members/"), json=body)
    ).status_code == 200
    assert (await call(client, world, "author", "GET", chat(world, made["number"]))).status_code == 404

    # An agent may not make a chat its person cannot open, nor close one to them.
    alone = await call(client, world, "agent_for_author", "POST", chats(world), json={"title": "Alone"})
    assert (alone.status_code, alone.json()["errors"][0]["code"]) == (403, "on_behalf_of_not_permitted")
    opened = await create_chat(client, world, "agent_for_author", access="project")
    shut = await call(
        client,
        world,
        "agent_for_author",
        "PATCH",
        chat(world, opened["number"]),
        json={"access": "members", "lock_version": opened["lock_version"]},
    )
    assert shut.status_code == 403
    assert (await call(client, world, "author", "GET", chat(world, opened["number"]))).json()["access"] == "project"
    both = await create_chat(client, world, "agent_for_author", members=["author"])
    assert (await call(client, world, "author", "GET", chat(world, both["number"]))).status_code == 200


async def test_an_agent_changes_owners_only_when_it_and_its_person_are_owners(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    def people(**roles: str) -> list[dict]:
        return [{"user_id": world.user(name).id, "role": role} for name, role in roles.items()]

    async def try_as_agent(number: int) -> tuple[int, str | None]:
        version = (await call(client, world, "author", "GET", chat(world, number))).json()["lock_version"]
        body = {"access": "project", "lock_version": version}
        resp = await call(client, world, "agent_for_author", "PATCH", chat(world, number), json=body)
        return resp.status_code, resp.json()["errors"][0]["code"] if resp.status_code != 200 else None

    cases = [
        ({"deleter": "owner", "author": "member", "agent_for_author": "owner"}, (403, "on_behalf_of_not_permitted")),
        ({"deleter": "owner", "author": "owner", "agent_for_author": "member"}, (403, "permission_denied")),
        ({"deleter": "owner", "author": "owner", "agent_for_author": "owner"}, (200, None)),
    ]
    for roles, expected in cases:
        made = await create_chat(client, world, "deleter")
        body = {"members": people(**roles), "lock_version": made["lock_version"]}
        listed = await call(client, world, "deleter", "PUT", chat(world, made["number"], "members/"), json=body)
        assert listed.status_code == 200, listed.text
        await forget_audit_throttle()
        before = len(await _refusals(db_session))
        assert await try_as_agent(made["number"]) == expected
        audited = len(await _refusals(db_session)) - before
        assert audited == (1 if expected[1] == "on_behalf_of_not_permitted" else 0)


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_a_redacted_span_is_read_only_by_a_signed_in_administrator(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await create_chat(client, world, members=["participant", "manager"])
    row = await chat_row(db_session, world, made["number"])
    passage = await add_message(db_session, row)
    start = WORDS.index("7731")
    span = {"start": start, "end": start + 4, "lock_version": passage.lock_version}
    redact = chat(world, made["number"], "passages/1/redact/")

    by_key = await call(client, world, "author", "POST", redact, json=span)
    assert (by_key.status_code, by_key.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")

    browser = await browser_headers(client, world.user("author").login)
    done = await client.post(redact, headers=browser, json=span)
    assert done.status_code == 200, done.text
    assert done.json()["message"]["text"] == "The gate code is [redacted] for the night crew."
    assert "7731" not in done.text and "no-store" in done.headers["cache-control"]
    again = await client.post(chat(world, made["number"], "passages/9/redact/"), headers=browser, json={})
    assert again.status_code == 404
    client.cookies.clear()

    tails = ("passages/", "revisions/", "redactions/")
    for who in ("author", "participant", "manager", "admin"):  # keys, an administrator's included
        for tail in tails:
            resp = await call(client, world, who, "GET", chat(world, made["number"], tail))
            assert resp.status_code == 200 and "7731" not in resp.text, (who, tail)
        found = await call(client, world, who, "GET", chat(world, made["number"], "passages/?q=7731"))
        assert found.json()["total_count"] == 0

    seen = {}
    for who in ("author", "participant", "manager", "admin"):
        headers = await browser_headers(client, world.user(who).login)
        texts = [(await client.get(chat(world, made["number"], tail), headers=headers)).text for tail in tails]
        seen[who] = [("7731" in text) for text in texts]
        client.cookies.clear()
    assert seen["author"] == seen["participant"] == [False, False, False]
    assert seen["manager"] == seen["admin"] == [False, False, True]

    [event] = await db_session.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_passage_redacted")
    )
    assert (event.resource_type, event.resource_id) == ("conversation", row.id)
    assert event.details["passage_number"] == 1 and "7731" not in str(event.details)


@pytest.mark.serial
async def test_an_agent_deletes_a_message_only_where_it_and_its_person_may(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """For a member with the permission 204; for somebody outside the chat 404 and one refusal; on its own 204."""
    made = await create_chat(client, world, members=["agent_for_author", "agent"])
    row = await chat_row(db_session, world, made["number"])
    for _ in range(3):
        await add_message(db_session, row)
    await forget_audit_throttle()

    async def delete(who: str, passage: int) -> int:
        url = chat(world, made["number"], f"passages/{passage}/")
        resp = await call(client, world, who, "DELETE", url)
        assert WORDS not in resp.text
        return resp.status_code

    assert await delete("agent", 1) == 404  # works for "member", who is not in the chat
    [refused] = await _refusals(db_session)
    assert (refused.user_id, refused.permission) == (world.user("agent").id, "manage_conversations")
    assert refused.details["on_behalf_of"] == world.user("member").id

    assert await delete("agent_for_author", 1) == 200
    assert await delete("author", 2) == 200  # the person's own key
    world.user("agent").works_for_id = None
    await db_session.commit()
    assert await delete("agent", 3) == 200

    shown = await call(client, world, "author", "GET", chat(world, made["number"], "passages/"))
    assert [m["text"] for m in shown.json()["items"]] == ["[deleted]"] * 3
    rows = await db_session.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "conversation_passage_deleted")
        .order_by(SecurityAuditLog.id)
    )
    acted = [(r.details["numbers"], r.details.get("on_behalf_of"), r.details.get("autonomous")) for r in rows]
    assert acted == [([1], world.user("author").id, None), ([2], None, None), ([3], None, True)]


@pytest.mark.serial
async def test_a_message_with_hidden_text_is_deleted_only_by_who_may_purge_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The delete destroys what the redaction keeps for administrators, so it asks for the same as a purge."""
    inside = ["participant", "manager", "agent_for_author"]
    made = await create_chat(client, world, members=inside)
    row = await chat_row(db_session, world, made["number"])
    passage = await add_message(db_session, row)
    await add_message(db_session, row)
    start = WORDS.index("7731")
    span = {"start": start, "end": start + 4, "lock_version": passage.lock_version}
    author = await browser_headers(client, world.user("author").login)
    done = await client.post(chat(world, made["number"], "passages/1/redact/"), headers=author, json=span)
    assert done.status_code == 200, done.text
    client.cookies.clear()
    url = chat(world, made["number"], "passages/1/")

    async def kept() -> list[str | None]:
        return list(await db_session.scalars(text("SELECT text FROM conv.passage_redactions")))

    for who in ("agent_for_author", "author", "manager"):  # keys; "manager" is a project administrator
        resp = await call(client, world, who, "DELETE", url)
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "api_key_not_allowed"), who
        assert "7731" not in resp.text
    # Without the right to delete at all, the answer is the one for any message.
    plain = await call(client, world, "participant", "DELETE", chat(world, made["number"], "passages/2/"))
    hidden = await call(client, world, "participant", "DELETE", url)
    assert (hidden.status_code, hidden.json()) == (plain.status_code, plain.json())
    assert hidden.status_code == 403
    author = await browser_headers(client, world.user("author").login)
    resp = await client.delete(url, headers=author)  # may delete messages, may not read hidden text
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "permission_denied")
    assert "7731" not in resp.text and await kept() == ["7731"]
    # A message without hidden text follows the plain rule.
    client.cookies.clear()
    assert (
        await call(client, world, "author", "DELETE", chat(world, made["number"], "passages/2/"))
    ).status_code == 200

    manager = await browser_headers(client, world.user("manager").login)
    assert (await client.delete(url, headers=manager)).status_code == 200
    assert await kept() == [None]
    shown = await client.get(chat(world, made["number"], "passages/"), headers=manager)
    assert [m["text"] for m in shown.json()["items"]] == ["[deleted]", "[deleted]"]
