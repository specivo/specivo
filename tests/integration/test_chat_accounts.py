"""Verified links: the code, what a link gives and takes back, and who decides over it.

Checked on the mapping, the member rows and what the user can open: a link
that only renamed a speaker would pass a test of the mapping alone.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.identity import ChatIdentity, LinkCode
from specivo.conversations.models.passage import Passage
from specivo.conversations.services.one_time_codes import hash_code
from specivo.models.member import Member
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers, token_headers
from tests.integration.chat_people_world import (
    ACCOUNTS,
    CLIENT,
    SECOND_CHAT,
    STAFF,
    check_code,
    link,
    link_code,
    map_to,
    members,
    opens,
    own_accounts,
    people,
    people_url,
    speaker_of,
    speakers_of,
    start,
    unlink,
    use_code,
    write,
)
from tests.integration.ingest_world import (
    CHAT_ID,
    SOURCES,
    build_ingest_world,
    chat_url,
    connect,
    conversation_of,
    create_source,
    make_code,
    message,
    sent,
)
from tests.integration.meeting_world import World, call, forget_audit_throttle, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

VERIFIED = ("member", "verified_identity")


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    return await build_ingest_world(db_session, "CAC")


async def _audit(db: AsyncSession, event: str) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# The code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "told"), [("Dana\n\u202eWong", "Dana Wong"), ("\u200b", "Someone")])
async def test_the_name_told_to_the_bot_is_one_clean_line(
    client: AsyncClient, db_session: AsyncSession, world: World, name: str, told: str
) -> None:
    source = await create_source(client, world)
    member = await db_session.get(User, world.user("member").id)
    assert member is not None
    member.display_name = name
    await db_session.commit()
    linked = await use_code(client, world, source, STAFF, await link_code(client, world, "member"))
    assert linked.json()["user_display_name"] == told


async def test_a_code_works_once_for_one_account(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await create_source(client, world)
    code = await link_code(client, world, "member")
    first = await use_code(client, world, source, STAFF, code)
    assert first.status_code == 200, first.text
    # The bot repeats the name to the sender, and learns nothing else about the user.
    assert set(first.json()) == {"external_user_id", "user_display_name", "verified_at"}
    member = world.user("member")
    assert first.json()["user_display_name"] == member.display_name
    assert member.email not in first.text and member.login not in first.text

    await forget_audit_throttle()
    for account in (CLIENT, STAFF):
        again = await use_code(client, world, source, account, code)
        assert (again.status_code, again.json()["errors"][0]["code"]) == (422, "link_code_invalid")
        assert code not in again.text
    [account] = await own_accounts(client, world, "member")
    assert (account["external_user_id"], account["source"]["name"]) == (STAFF, "Harbour bot")
    assert await db_session.scalar(select(ChatIdentity.user_id).where(ChatIdentity.external_user_id == CLIENT)) is None
    [row] = await _audit(db_session, "chat_account_linked")
    assert row.user_id == world.user("bot").id
    assert row.details["user_id"] == world.user("member").id and row.details["by"] == "code"
    assert STAFF not in str(row.details)
    [refused] = await _audit(db_session, "conversation_ingest_refused")
    assert refused.details["code"] == "link_code_invalid"


async def test_an_expired_replaced_or_unknown_code_is_refused_alike(
    client: AsyncClient, db_session: AsyncSession, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    source = await create_source(client, world)
    caplog.set_level(logging.DEBUG)
    replaced = await link_code(client, world, "member")
    current = await link_code(client, world, "member")
    answers = [await use_code(client, world, source, STAFF, c) for c in (replaced, "ABCDE-FGHJK-MNPQR-STVWX-YZ012")]
    await db_session.execute(
        update(LinkCode)
        .where(LinkCode.code_hash == hash_code(current))
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()
    answers.append(await use_code(client, world, source, STAFF, current))
    assert {a.status_code for a in answers} == {422}
    assert len({a.text for a in answers}) == 1
    too_long = await use_code(client, world, source, STAFF, current * 3)
    assert too_long.status_code == 422 and current not in too_long.text
    assert replaced not in caplog.text and current not in caplog.text
    assert await own_accounts(client, world, "member") == []


async def test_a_connect_code_links_nobody(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    assert (await use_code(client, world, source, STAFF, await make_code(client, world))).status_code == 422
    code = await link_code(client, world, "author")
    resp = await call(client, world, "bot", "PUT", chat_url(source), json={"connect_code": code})
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (422, "connect_code_invalid")
    assert (await use_code(client, world, source, STAFF, code)).status_code == 200


async def test_only_a_signed_in_person_makes_a_code_or_removes_a_link(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    for who in ("member", "scoped", "agent", "bot", "admin"):
        resp = await call(client, world, who, "POST", ACCOUNTS)
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "api_key_not_allowed"), who
    made = await client.post(ACCOUNTS, headers=await token_headers(client, world.user("member").login))
    assert made.status_code == 201 and "no-store" in made.headers["cache-control"]
    assert (await use_code(client, world, source, STAFF, made.json()["code"])).status_code == 200
    [account] = await own_accounts(client, world, "member")
    assert (await call(client, world, "member", "DELETE", f"{ACCOUNTS}{account['id']}/")).status_code == 403
    assert await unlink(client, world, "participant", account["id"]) == 404  # not theirs
    assert len(await own_accounts(client, world, "member")) == 1
    assert await unlink(client, world, "member", account["id"]) == 204
    assert await unlink(client, world, "member", account["id"]) == 404


async def test_a_bot_links_accounts_of_its_own_source_only(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await create_source(client, world)
    other = await create_source(client, world, bot="bot_for_author", name="Yard bot")
    code = await link_code(client, world, "member")
    for who in ("bot_for_author", "stranger_bot", "admin", "member"):
        assert (await use_code(client, world, source, STAFF, code, bot=who)).status_code == 404, who
    assert (await use_code(client, world, other, STAFF, code, bot="bot_for_author")).status_code == 200
    rows = (await db_session.execute(select(ChatIdentity.source_id, ChatIdentity.user_id))).tuples().all()
    assert rows == [(other["id"], world.user("member").id)]


async def test_an_account_of_somebody_else_cannot_be_taken_over(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    await link(client, world, source, STAFF, "member")
    code = await link_code(client, world, "participant")
    resp = await use_code(client, world, source, STAFF, code)
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (409, "account_already_linked")
    assert world.user("member").login not in resp.text
    assert len(await own_accounts(client, world, "member")) == 1
    assert await own_accounts(client, world, "participant") == []


async def test_a_checked_code_names_its_maker_and_still_works(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await create_source(client, world)
    code = await link_code(client, world, "member")
    for _again in range(2):
        checked = await check_code(client, world, source, STAFF, code)
        assert (checked.status_code, checked.json()) == (200, {"user_display_name": world.user("member").display_name})
    assert await own_accounts(client, world, "member") == []
    assert list(await db_session.scalars(select(ChatIdentity))) == []  # the check does not even note the account

    rows = await _audit(db_session, "chat_link_code_checked")
    assert [(row.user_id, row.details["user_id"]) for row in rows] == [
        (world.user("bot").id, world.user("member").id)
    ] * 2
    assert code not in str([row.details for row in rows]) and STAFF not in str([row.details for row in rows])
    assert (await use_code(client, world, source, STAFF, code)).status_code == 200


async def test_a_check_is_refused_as_linking_is(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await create_source(client, world)
    await create_source(client, world, bot="bot_for_author", name="Yard bot")
    await link(client, world, source, STAFF, "member")
    code = await link_code(client, world, "participant")
    for who in ("bot_for_author", "stranger_bot", "admin", "participant"):
        assert (await check_code(client, world, source, CLIENT, code, bot=who)).status_code == 404, who

    taken = await check_code(client, world, source, STAFF, code)
    assert (taken.status_code, taken.json()["errors"][0]["code"]) == (409, "account_already_linked")
    assert world.user("participant").display_name not in taken.text
    await forget_audit_throttle()
    await db_session.execute(update(LinkCode).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    await db_session.commit()
    for bad in (code, "WRONG"):
        resp = await check_code(client, world, source, CLIENT, bad)
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (422, "link_code_invalid")
    refused = [row.details["code"] for row in await _audit(db_session, "conversation_ingest_refused")]
    assert {"account_already_linked", "link_code_invalid"} <= set(refused)
    assert await _audit(db_session, "chat_link_code_checked") == []


async def test_a_check_needs_an_active_source_and_user_and_cleans_the_name(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await create_source(client, world)
    code = await link_code(client, world, "member")
    member = await db_session.get_one(User, world.user("member").id)
    member.display_name = "Dana\n\u202eWong"
    await db_session.commit()
    checked = await check_code(client, world, source, STAFF, code)
    assert checked.json() == {"user_display_name": "Dana Wong"}
    member.status = "locked"
    await db_session.commit()
    assert (await check_code(client, world, source, STAFF, code)).status_code == 422
    body = {"lock_version": source["lock_version"], "status": "paused"}
    await call(client, world, "admin", "PATCH", f"{SOURCES}{source['id']}/", json=body)
    paused = await check_code(client, world, source, STAFF, code)
    assert (paused.status_code, paused.json()["errors"][0]["code"]) == (409, "source_paused")


async def test_checks_and_links_share_one_limit(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    for _n in range(15):
        assert (await check_code(client, world, source, STAFF, "WRONG")).status_code == 422
        assert (await use_code(client, world, source, STAFF, "WRONG")).status_code == 422
    assert (await check_code(client, world, source, STAFF, "WRONG")).status_code == 429
    assert (await use_code(client, world, source, STAFF, "WRONG")).status_code == 429


async def test_tries_are_limited(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world)
    codes = [(await use_code(client, world, source, STAFF, "WRONG")).status_code for _n in range(31)]
    assert codes[:30] == [422] * 30 and codes[30] == 429
    headers = await browser_headers(client, world.user("member").login)
    made = [(await client.post(ACCOUNTS, headers=headers)).status_code for _n in range(11)]
    assert made == [201] * 10 + [429]


# ---------------------------------------------------------------------------
# What a link gives
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_a_link_maps_and_admits_and_removing_it_takes_the_membership_back(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    member = world.user("member")
    await write(client, world, source, STAFF, "1", name="Someone")
    assert await opens(client, db_session, world, source, "member") == 404

    await link(client, world, source, STAFF, "member")
    speaker = await speaker_of(db_session, source, STAFF)
    assert (speaker.user_id, speaker.mapped_by, speaker.mapped_by_id) == (member.id, "auto", None)
    assert (await members(db_session, source))[member.id] == VERIFIED
    assert await opens(client, db_session, world, source, "member") == 200
    shown = (await people(client, db_session, world, source))[STAFF]
    assert (shown["role"], shown["verified"], shown["name"]) == ("staff", True, member.display_name)

    # A chat connected later: mapped and a member with the first message.
    await connect(client, world, source, chat_id=SECOND_CHAT)
    assert member.id not in await members(db_session, source, SECOND_CHAT)
    await write(client, world, source, STAFF, "1", chat_id=SECOND_CHAT)
    assert (await speaker_of(db_session, source, STAFF, SECOND_CHAT)).user_id == member.id
    assert (await members(db_session, source, SECOND_CHAT))[member.id] == VERIFIED
    assert await opens(client, db_session, world, source, "member", SECOND_CHAT) == 200

    [account] = await own_accounts(client, world, "member")
    assert await unlink(client, world, "member", account["id"]) == 204
    for chat_id in (CHAT_ID, SECOND_CHAT):
        assert member.id not in await members(db_session, source, chat_id)
        assert await opens(client, db_session, world, source, "member", chat_id) == 404
        speaker = await speaker_of(db_session, source, STAFF, chat_id)
        assert (speaker.user_id, speaker.mapped_by) == (member.id, "auto")  # who wrote those messages
        assert speaker.retired_at is not None
    # New messages of the account bring nobody back, and a new chat does not know it.
    await write(client, world, source, STAFF, "2", now=True)
    assert member.id not in await members(db_session, source)
    await connect(client, world, source, chat_id="-3")
    await write(client, world, source, STAFF, "1", chat_id="-3", now=True)
    assert (await speaker_of(db_session, source, STAFF, "-3")).mapped_by is None

    changes = [r for r in await _audit(db_session, "conversation_members_changed")]
    assert [(r.details["added"], r.details["removed"], r.details["origin"]) for r in changes] == [
        ([member.id], [], "verified_identity"),
        ([member.id], [], "verified_identity"),
        ([], [member.id], "verified_identity"),
        ([], [member.id], "verified_identity"),
    ]
    assert [r.details["by"] for r in await _audit(db_session, "chat_account_unlinked")] == ["user"]


@pytest.mark.serial
async def test_the_member_list_version_moves_with_a_link(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    before = await conversation_of(db_session, source)
    assert before is not None
    version, number = before.lock_version, before.number
    await link(client, world, source, STAFF, "member")
    body = {"members": [{"user_id": world.user("author").id, "role": "owner"}], "lock_version": version}
    url = f"/api/v1/projects/{world.project.key}/conversations/chat/{number}/members/"
    assert (await call(client, world, "author", "PUT", url, json=body)).status_code == 409


@pytest.mark.serial
async def test_somebody_who_only_joined_or_reacted_is_no_member(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await link(client, world, source, STAFF, "member")
    await write(client, world, source, CLIENT, "1")
    base = {"occurred_at": message("1")["occurred_at"], "sender": {"external_user_id": STAFF}}
    events = [
        {"type": "member", "action": "joined", **base},
        {"type": "reaction", "external_id": "1", "emoji": "ok", "action": "add", **base},
    ]
    assert [r["result"] for r in await sent(client, world, source, *events)] == ["updated", "updated"]
    assert (await speaker_of(db_session, source, STAFF)).user_id == world.user("member").id
    assert world.user("member").id not in await members(db_session, source)
    await write(client, world, source, STAFF, "2", minute=1)
    assert (await members(db_session, source))[world.user("member").id] == VERIFIED


@pytest.mark.serial
async def test_a_first_link_takes_over_nothing_mapped_to_somebody_else(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """What was said by hand stays for the earlier messages; the next ones are the user's."""
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    assert (await map_to(client, db_session, world, source, STAFF, external_name="Dana Wong")).status_code == 200
    await link(client, world, source, STAFF, "member")
    member = world.user("member")
    assert await _roles(client, db_session, world, source) == [("Dana Wong", "client", True)]
    assert member.id not in await members(db_session, source)
    await write(client, world, source, STAFF, "2", now=True)
    assert await _roles(client, db_session, world, source) == [
        ("Dana Wong", "client", True),
        (member.display_name, "staff", False),
    ]
    assert (await members(db_session, source))[member.id] == VERIFIED
    # Said by hand after the link, it stays for this chat.
    row = (await speakers_of(db_session, source, STAFF))[1]
    url = await people_url(db_session, world, source)
    assert (await call(client, world, "author", "PATCH", f"{url}{row.id}/", json={})).status_code == 200
    await write(client, world, source, STAFF, "3", now=True)
    assert [s.user_id for s in await speakers_of(db_session, source, STAFF)] == [None, None]


@pytest.mark.serial
async def test_after_a_first_link_ended_a_guest_late_messages_are_still_the_guests(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The first link leaves no time on the account: the user's part begins where the guest's ended."""
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1", minute=5)
    assert (await map_to(client, db_session, world, source, STAFF, external_name="Dana Wong")).status_code == 200
    await link(client, world, source, STAFF, "member")
    await write(client, world, source, STAFF, "2", now=True)
    await _unlink_only(client, world, "member")
    await write(client, world, source, STAFF, "0", minute=1)
    guest, user = sorted(await speakers_of(db_session, source, STAFF), key=lambda s: s.id)
    assert (guest.period_started_at, user.period_started_at) == (None, guest.retired_at)
    stored = await db_session.execute(
        select(Passage.external_id, Passage.speaker_id).where(Passage.speaker_id.in_([guest.id, user.id]))
    )
    assert {external_id: speaker_id for external_id, speaker_id in stored.all()} == {
        "1": guest.id,
        "2": user.id,
        "0": guest.id,
    }


@pytest.mark.serial
async def test_leaving_the_project_closes_the_chat(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    await link(client, world, source, STAFF, "member")
    assert await opens(client, db_session, world, source, "member") == 200
    row = await db_session.scalar(select(Member).where(Member.user_id == world.user("member").id))
    await db_session.delete(row)
    await db_session.commit()
    clear_role_cache(db_session)
    assert await opens(client, db_session, world, source, "member") == 404
    assert (await people(client, db_session, world, source))[STAFF]["role"] == "client"


async def _roles(client: AsyncClient, db: AsyncSession, world: World, source: dict) -> list[tuple[str, str, bool]]:
    """Name, role and whether it ended, of each person of the chat."""
    resp = await call(client, world, "author", "GET", await people_url(db, world, source))
    return [(p["name"], p["role"], p["ended_at"] is not None) for p in resp.json()["items"]]


@pytest.mark.serial
async def test_after_an_unlink_the_account_is_a_stranger_and_old_messages_stay(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The account may have changed hands: whoever writes with it now is a client until somebody links it again."""
    source = await start(client, db_session, world)
    member, participant = world.user("member"), world.user("participant")
    await write(client, world, source, STAFF, "1", name="Dana")
    react = {"type": "reaction", "external_id": "1", "emoji": "ok", "sender": {"external_user_id": STAFF}}
    await sent(client, world, source, {**react, "action": "add", "occurred_at": message("1", minute=1)["occurred_at"]})
    await link(client, world, source, STAFF, "member")
    await _unlink_only(client, world, "member")

    # What happens to the old message is still the old person's: an edit, and a reaction taken back.
    await write(client, world, source, STAFF, "1", name="Dana", version=1, text="Edited.")
    gone = {**react, "action": "remove", "occurred_at": message("1", minute=2)["occurred_at"]}
    assert [r["result"] for r in await sent(client, world, source, gone)] == ["updated"]
    assert len(await speakers_of(db_session, source, STAFF)) == 1

    await write(client, world, source, STAFF, "2", name="Dana", now=True)
    assert await _roles(client, db_session, world, source) == [
        (member.display_name, "staff", True),
        ("Dana", "client", False),
    ]
    old, new = await speakers_of(db_session, source, STAFF)
    texts = (await db_session.execute(select(Passage.text, Passage.speaker_id).order_by(Passage.number))).all()
    assert [tuple(t) for t in texts] == [("Edited.", old.id), (message("2")["text"], new.id)]
    assert (new.user_id, new.mapped_by) == (None, None)

    # Somebody else links it: what was written before that is not theirs and lets them in nowhere.
    await link(client, world, source, STAFF, "participant")
    assert await _roles(client, db_session, world, source) == [
        (member.display_name, "staff", True),
        ("Dana", "client", True),
    ]
    assert set(await members(db_session, source)) == {world.user("author").id}
    await write(client, world, source, STAFF, "3", name="Dana", now=True)
    assert (await members(db_session, source))[participant.id] == VERIFIED
    # The first person again: a new period too, whoever wrote in between.
    await _unlink_only(client, world, "participant")
    await link(client, world, source, STAFF, "member")
    assert set(await members(db_session, source)) == {world.user("author").id}
    await write(client, world, source, STAFF, "4", name="Dana", now=True)
    owners = [(s.user_id, s.retired_at is None) for s in await speakers_of(db_session, source, STAFF)]
    assert owners == [(member.id, False), (None, False), (participant.id, False), (member.id, True)]
    assert set(await members(db_session, source)) == {world.user("author").id, member.id}


@pytest.mark.serial
async def test_what_comes_late_is_of_whoever_had_the_account_then(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A queue sent after an outage, or a history import, after the account went to somebody else."""
    source = await start(client, db_session, world)
    await connect(client, world, source, chat_id=SECOND_CHAT)
    member, participant = world.user("member"), world.user("participant")
    await write(client, world, source, STAFF, "1", name="Dana")
    await link(client, world, source, STAFF, "member")
    await _unlink_only(client, world, "member")
    await link(client, world, source, STAFF, "participant")
    for chat_id in (CHAT_ID, SECOND_CHAT):
        await write(client, world, source, STAFF, "2", name="Dana", minute=3, chat_id=chat_id)
        await write(client, world, source, STAFF, "3", name="Dana", minute=2, chat_id=chat_id)
        await write(client, world, source, STAFF, "2", name="Dana", minute=3, chat_id=chat_id, version=1)
        assert participant.id not in await members(db_session, source, chat_id)
    assert await _roles(client, db_session, world, source) == [(member.display_name, "staff", True)]
    # Where the account was not known, nobody can say whose it was.
    [stranger] = await speakers_of(db_session, source, STAFF, SECOND_CHAT)
    assert (stranger.mapped_by, stranger.retired_at is not None) == (None, True)
    await write(client, world, source, STAFF, "4", chat_id=SECOND_CHAT, now=True)
    assert [s.user_id for s in await speakers_of(db_session, source, STAFF, SECOND_CHAT)] == [None, participant.id]
    assert (await members(db_session, source, SECOND_CHAT))[participant.id] == VERIFIED


@pytest.mark.serial
async def test_a_late_message_is_not_given_to_a_later_holder_of_the_account(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The first holder wrote nothing in this chat; the second did, and has given the account up too."""
    source = await start(client, db_session, world)
    member, participant = world.user("member"), world.user("participant")
    await link(client, world, source, STAFF, "member")
    await _unlink_only(client, world, "member")
    await write(client, world, source, STAFF, "gap", now=True)
    await link(client, world, source, STAFF, "participant")
    await write(client, world, source, STAFF, "theirs", now=True)
    await _unlink_only(client, world, "participant")
    await write(client, world, source, STAFF, "old", minute=1)
    await write(client, world, source, STAFF, "older", minute=0)
    first, gap, theirs = sorted(
        await speakers_of(db_session, source, STAFF), key=lambda s: (s.period_started_at is not None, s.retired_at)
    )
    assert [s.user_id for s in (first, gap, theirs)] == [None, None, participant.id]
    # One after the other, with no overlap and nothing between them.
    assert (first.retired_at, gap.retired_at) == (gap.period_started_at, theirs.period_started_at)
    assert member.id not in await members(db_session, source)


@pytest.mark.serial
async def test_a_reaction_taken_back_does_not_return_after_an_unlink(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The later event came first, then the link changed, then the earlier one."""
    source = await start(client, db_session, world)
    await write(client, world, source, CLIENT, "1")
    await link(client, world, source, STAFF, "member")
    base = {"type": "reaction", "external_id": "1", "emoji": "ok", "sender": {"external_user_id": STAFF}}
    gone = {**base, "action": "remove", "occurred_at": message("1", minute=2)["occurred_at"]}
    await sent(client, world, source, gone)
    await _unlink_only(client, world, "member")
    late = {**base, "action": "add", "occurred_at": message("1", minute=1)["occurred_at"]}
    assert [r["result"] for r in await sent(client, world, source, late)] == ["stale"]


@pytest.mark.serial
async def test_the_account_of_a_deleted_user_is_a_stranger(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1", name="Dana")
    await link(client, world, source, STAFF, "participant")
    await db_session.delete(await db_session.get(User, world.user("participant").id))
    await db_session.commit()
    await write(client, world, source, STAFF, "2", name="Dana", now=True)
    old, new = await speakers_of(db_session, source, STAFF)
    assert (old.user_id, old.retired_at is not None) == (None, True)
    assert (new.mapped_by, new.retired_at) == (None, None)
    # The next link is not the account's first: it covers nothing written before.
    await link(client, world, source, STAFF, "member")
    assert world.user("member").id not in await members(db_session, source)


@pytest.mark.serial
async def test_a_locked_user_is_let_in_nowhere(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await start(client, db_session, world)
    await link(client, world, source, STAFF, "member")
    member = await db_session.get(User, world.user("member").id)
    assert member is not None
    member.status = "locked"
    await db_session.commit()
    await write(client, world, source, STAFF, "1")
    assert member.id not in await members(db_session, source)
    assert [role for _name, role, _ended in await _roles(client, db_session, world, source)] == ["client"]


@pytest.mark.serial
async def test_a_changed_link_ends_every_mapping_and_the_memory(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Also a mapping by hand to the user, and a guest the project remembers for the account."""
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    await connect(client, world, source, chat_id=SECOND_CHAT)
    await write(client, world, source, STAFF, "1", chat_id=SECOND_CHAT)
    await map_to(client, db_session, world, source, STAFF, user_id=world.user("member").id)
    await map_to(client, db_session, world, source, STAFF, chat_id=SECOND_CHAT, external_name="Dana Wong")
    await link(client, world, source, STAFF, "member")
    # Mapped by hand to the very user who linked: it goes on, and they are a member now.
    assert (await speaker_of(db_session, source, STAFF)).retired_at is None
    assert (await members(db_session, source))[world.user("member").id] == VERIFIED
    await _unlink_only(client, world, "member")
    for chat_id in (CHAT_ID, SECOND_CHAT):
        await write(client, world, source, STAFF, "2", now=True, chat_id=chat_id)
        found = await speakers_of(db_session, source, STAFF, chat_id)
        assert [(s.mapped_by, s.retired_at is None) for s in found] == [("person", False), (None, True)]


@pytest.mark.serial
async def test_a_code_reaches_only_the_projects_the_bot_may_send_to(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The bot lost its role in one project: a code it passes on gives nothing there; an administrator's link does."""
    source = await start(client, db_session, world)
    role = await db_session.scalar(select(Role).where(Role.name == "CAC Bot"))
    assert role is not None
    there = await join(db_session, world.user("bot"), world.other, role)
    await db_session.commit()
    codes = f"/api/v1/projects/{world.other.key}/conversations/connect-codes/"
    code = (await call(client, world, "other_member", "POST", codes, json={})).json()["code"]
    url = chat_url(source, chat_id=SECOND_CHAT)
    assert (await call(client, world, "bot", "PUT", url, json={"connect_code": code})).status_code == 201
    for chat_id in (CHAT_ID, SECOND_CHAT):
        await write(client, world, source, STAFF, "1", chat_id=chat_id)
    await db_session.delete(there)
    await db_session.commit()
    clear_role_cache(db_session)

    await link(client, world, source, STAFF, "scoped")
    user = world.user("scoped").id
    assert user in await members(db_session, source)
    assert user not in await members(db_session, source, SECOND_CHAT)
    assert (await speaker_of(db_session, source, STAFF, SECOND_CHAT)).mapped_by is None
    browser = await browser_headers(client, world.user("admin").login)
    link_url = f"{SOURCES}{source['id']}/links/{STAFF}/"
    assert (await client.put(link_url, headers=browser, json={"user_id": user})).status_code == 200
    assert user in await members(db_session, source, SECOND_CHAT)
    # Taking a link back needs no right of the bot: it goes everywhere.
    await _unlink_only(client, world, "scoped")
    assert user not in {**await members(db_session, source), **await members(db_session, source, SECOND_CHAT)}


# ---------------------------------------------------------------------------
# People decide over a link
# ---------------------------------------------------------------------------


async def _put_members(client: AsyncClient, db: AsyncSession, world: World, source: dict, **roles: str) -> int:
    row = await conversation_of(db, source)
    assert row is not None
    body = {
        "members": [{"user_id": world.user(who).id, "role": role} for who, role in roles.items()],
        "lock_version": row.lock_version,
    }
    url = f"/api/v1/projects/{world.project.key}/conversations/chat/{row.number}/members/"
    return (await call(client, world, "author", "PUT", url, json=body)).status_code


async def _unlink_only(client: AsyncClient, world: World, who: str) -> None:
    [account] = await own_accounts(client, world, who)
    assert await unlink(client, world, who, account["id"]) == 204


@pytest.mark.serial
async def test_a_membership_given_by_hand_outlives_the_link(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    assert await _put_members(client, db_session, world, source, author="owner", member="member") == 200
    await link(client, world, source, STAFF, "member")
    assert (await members(db_session, source))[world.user("member").id] == ("member", "person")
    await _unlink_only(client, world, "member")
    assert await opens(client, db_session, world, source, "member") == 200


@pytest.mark.serial
async def test_a_role_given_by_hand_outlives_the_link(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A link makes plain members only; an owner made one of them an owner, so it is that owner's decision now."""
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    await link(client, world, source, STAFF, "member")
    # Saving the list with the member in it changes nothing about where they come from.
    assert (
        await _put_members(client, db_session, world, source, author="owner", member="member", manager="member") == 200
    )
    assert (await members(db_session, source))[world.user("member").id] == VERIFIED
    assert await _put_members(client, db_session, world, source, author="owner", member="owner") == 200
    await _unlink_only(client, world, "member")
    assert (await members(db_session, source))[world.user("member").id] == ("owner", "person")


@pytest.mark.serial
async def test_an_owner_keeps_their_role_when_they_link(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    await link(client, world, source, STAFF, "author")
    assert (await members(db_session, source))[world.user("author").id] == ("owner", "person")
    await _unlink_only(client, world, "author")
    assert (await members(db_session, source))[world.user("author").id] == ("owner", "person")


@pytest.mark.serial
async def test_somebody_taken_out_by_hand_stays_out(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    await link(client, world, source, STAFF, "member")
    assert await _put_members(client, db_session, world, source, author="owner") == 200
    # Neither a new message nor a new link brings them back.
    await write(client, world, source, STAFF, "2", minute=1)
    await _unlink_only(client, world, "member")
    await link(client, world, source, STAFF, "member")
    await write(client, world, source, STAFF, "3", now=True)
    assert world.user("member").id not in await members(db_session, source)
    assert await opens(client, db_session, world, source, "member") == 404
    # Adding them by hand does, and it ends the removal.
    assert await _put_members(client, db_session, world, source, author="owner", member="member") == 200
    assert await opens(client, db_session, world, source, "member") == 200


@pytest.mark.serial
async def test_one_of_two_accounts_keeps_the_membership(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    for account in (STAFF, "701"):
        await write(client, world, source, account, account)
        await link(client, world, source, account, "member")
    first, second = await own_accounts(client, world, "member")
    assert await unlink(client, world, "member", first["id"]) == 204
    assert await opens(client, db_session, world, source, "member") == 200
    assert await unlink(client, world, "member", second["id"]) == 204
    assert await opens(client, db_session, world, source, "member") == 404


# ---------------------------------------------------------------------------
# Administrators
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_an_administrator_sets_moves_and_removes_a_link(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await start(client, db_session, world)
    await write(client, world, source, STAFF, "1")
    url = f"{SOURCES}{source['id']}/links/{STAFF}/"
    member, participant = world.user("member").id, world.user("participant").id
    key = await call(client, world, "admin", "PUT", url, json={"user_id": member})
    assert (key.status_code, key.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")
    browser = await browser_headers(client, world.user("admin").login)
    for who in ("manager", "member", "bot"):
        assert (await call(client, world, who, "PUT", url, json={"user_id": member})).status_code == 403, who
        assert (await call(client, world, who, "DELETE", url)).status_code == 403, who
        assert (await call(client, world, who, "GET", f"{SOURCES}{source['id']}/links/")).status_code == 403, who
    for nobody in (world.user("agent").id, 2_000_000_000):
        resp = await client.put(url, headers=browser, json={"user_id": nobody})
        assert (resp.status_code, resp.json()["errors"][0]["field"]) == (422, "user_id")

    assert (await client.put(url, headers=browser, json={"user_id": member})).status_code == 200
    assert await opens(client, db_session, world, source, "member") == 200
    moved = await client.put(url, headers=browser, json={"user_id": participant})
    assert moved.json()["user"]["id"] == participant
    assert set(await members(db_session, source)) == {world.user("author").id}  # it wrote as the other one
    assert [s.user_id for s in await speakers_of(db_session, source, STAFF)] == [member]
    assert await opens(client, db_session, world, source, "participant") == 404
    await write(client, world, source, STAFF, "2", now=True)
    assert [s.user_id for s in await speakers_of(db_session, source, STAFF)] == [member, participant]
    listed = (await call(client, world, "admin", "GET", f"{SOURCES}{source['id']}/links/")).json()
    assert [(i["external_user_id"], i["user"]["id"]) for i in listed["items"]] == [(STAFF, participant)]

    assert (await call(client, world, "admin", "DELETE", url)).status_code == 204
    assert (await call(client, world, "admin", "DELETE", url)).status_code == 404
    assert set(await members(db_session, source)) == {world.user("author").id}
    linked = [(r.details["user_id"], r.details["by"]) for r in await _audit(db_session, "chat_account_linked")]
    unlinked = [(r.details["user_id"], r.details["by"]) for r in await _audit(db_session, "chat_account_unlinked")]
    assert linked == unlinked == [(member, "administrator"), (participant, "administrator")]
    assert all(r.user_id == world.user("admin").id for r in await _audit(db_session, "chat_account_unlinked"))
