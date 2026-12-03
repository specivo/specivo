"""Transcript review over REST: edit, split, merge, delete, verify, the history, and who may do what.

Non-admin users throughout (``meeting_world``). Covers the status codes of
every route, the optimistic lock between two editors, the permission matrix
(a viewer may read the history but not edit; anyone who cannot open a
restricted meeting gets 404 on every route, history included, with nothing of
it in the body), verify as a signed-in person's act only (403
``api_key_not_allowed`` for any key), and "on behalf of" for a person's own
key, an agent for a permitted person, an agent whose person may not (403, or
404 audited for a restricted meeting the person cannot open), and an
autonomous agent.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import PassageRevision
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.factories.user import TEST_PASSWORD
from tests.factories.user import ServiceAccountFactory
from tests.integration.meeting_world import (
    EDITOR,
    World,
    build_world,
    call,
    create_meeting,
    forget_audit_throttle,
    join,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET_TEXT = "The acquisition closes in March"
CUES = (
    ("Alex Kim", "Good morning."),
    ("Priya Nair", "Morning. The build is green."),
    ("Alex Kim", "We ship Friday. Tests first."),
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MRV")


def _vtt(*cues: tuple[str, str]) -> bytes:
    body = "WEBVTT\n\n" + "".join(
        f"00:00:{i * 4:02d}.000 --> 00:00:{i * 4 + 4:02d}.000\n<v {speaker}>{text}</v>\n\n"
        for i, (speaker, text) in enumerate(cues)
    )
    return body.encode()


async def _meeting_with(
    client: AsyncClient, world: World, *cues: tuple[str, str], who: str = "author", **fields: object
) -> int:
    number = int((await create_meeting(client, world, who, **fields))["number"])
    files = {"file": ("call.vtt", _vtt(*(cues or CUES)), "text/vtt")}
    resp = await call(client, world, who, "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    return number


async def _passages(client: AsyncClient, world: World, number: int, who: str = "author") -> dict[int, dict]:
    resp = await call(client, world, who, "GET", f"{world.base}{number}/passages/")
    assert resp.status_code == 200, resp.text
    return {p["number"]: p for p in resp.json()["items"]}


async def _history(client: AsyncClient, world: World, number: int, who: str = "author", **params: object) -> dict:
    resp = await call(client, world, who, "GET", f"{world.base}{number}/revisions/", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _edit(client: AsyncClient, world: World, number: int, passage: int, who: str, **body: object) -> Response:
    if "lock_version" not in body:
        body["lock_version"] = (await _passages(client, world, number))[passage]["lock_version"]
    return await call(client, world, who, "PATCH", f"{world.base}{number}/passages/{passage}/", json=body)


async def _session(client: AsyncClient, world: World, who: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": world.user(who).login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _code(resp: Response) -> str:
    return str(resp.json()["errors"][0]["code"])


# ---------------------------------------------------------------------------
# Operations and status codes
# ---------------------------------------------------------------------------


async def test_every_operation_answers_and_the_history_lists_them_in_order(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    base = f"{world.base}{number}/passages"

    resp = await _edit(client, world, number, 1, "author", text="Good morning, all.")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["transcript_status"] == "imported" and body["passages"][0]["text"] == "Good morning, all."

    resp = await call(client, world, "author", "POST", f"{base}/3/split/", json={"at": 15})
    assert resp.status_code == 200, resp.text
    first, second = resp.json()["passages"]
    assert (first["number"], first["text"]) == (3, "We ship Friday.")
    assert (second["number"], second["text"]) == (4, "Tests first.")
    assert first["end_ms"] == second["start_ms"] and 8_000 < first["end_ms"] < 12_000
    assert first["speaker"] == second["speaker"] == "Alex Kim"

    resp = await call(client, world, "author", "POST", f"{base}/3/merge/")
    assert resp.status_code == 200, resp.text
    assert resp.json()["passages"][0]["text"] == "We ship Friday. Tests first."
    assert resp.json()["removed_numbers"] == [4]

    resp = await call(client, world, "author", "DELETE", f"{base}/2/")
    assert resp.status_code == 204
    assert sorted(await _passages(client, world, number)) == [1, 3]

    history = await _history(client, world, number)
    assert history["total_count"] == 5
    assert [r["action"] for r in history["items"]] == ["import", "edit_text", "split", "merge", "delete"]
    # Ids are UUID v7 from the passages' times, so they do not sort by change; the list is in change order (above).
    assert len({r["id"] for r in history["items"]}) == 5
    author = world.user("author")
    assert all(r["user"]["id"] == author.id and r["via_api_key"] for r in history["items"])
    # One passage's history: the split that made 4 and the merge that ended it.
    four = await _history(client, world, number, passage=4)
    assert [r["action"] for r in four["items"]] == ["split", "merge"]
    page = await _history(client, world, number, offset=1, limit=2)
    assert [r["action"] for r in page["items"]] == ["edit_text", "split"] and page["total_count"] == 5


async def test_refusals(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    base = f"{world.base}{number}/passages"
    cases = [
        (await call(client, world, "author", "POST", f"{base}/1/split/", json={"at": 13}), 422, "bad_split_point"),
        (await call(client, world, "author", "POST", f"{base}/1/merge/"), 422, "different_speakers"),
        (await call(client, world, "author", "POST", f"{base}/3/merge/", json={"force": True}), 422, "no_next_passage"),
        (await call(client, world, "author", "POST", f"{base}/9/split/", json={"at": 2}), 404, "not_found"),
        (await call(client, world, "author", "DELETE", f"{base}/9/"), 404, "not_found"),
        (await _edit(client, world, number, 1, "author", lock_version=1, text=" "), 422, "validation_error"),
        (await _edit(client, world, number, 1, "author", lock_version=1), 422, "validation_error"),
    ]
    for resp, status, code in cases:
        assert resp.status_code == status, resp.text
        assert _code(resp) == code, resp.text
    forced = await call(client, world, "author", "POST", f"{base}/1/merge/", json={"force": True})
    assert forced.status_code == 200 and forced.json()["passages"][0]["speaker"] == "Alex Kim"


async def test_criterion_5_the_second_save_of_one_passage_is_a_conflict(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    lock = (await _passages(client, world, number))[2]["lock_version"]
    first = await _edit(client, world, number, 2, "author", lock_version=lock, text="Morning.")
    second = await _edit(client, world, number, 2, "deleter", lock_version=lock, text="Morning, team.")
    assert first.status_code == 200
    assert second.status_code == 409 and _code(second) == "conflict_lock_version"
    split = await call(
        client,
        world,
        "deleter",
        "POST",
        f"{world.base}{number}/passages/2/split/",
        json={"at": 3, "lock_version": lock},
    )
    assert split.status_code == 409
    assert (await _passages(client, world, number))[2]["text"] == "Morning."
    assert [r["action"] for r in (await _history(client, world, number))["items"]] == ["import", "edit_text"]


# ---------------------------------------------------------------------------
# Verify (criteria 4 and 6)
# ---------------------------------------------------------------------------


async def test_criterion_4_verify_in_a_session_and_an_edit_unverifies(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    headers = await _session(client, world, "author")
    resp = await client.post(f"{world.base}{number}/verify/", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    author = world.user("author")
    assert body["transcript_status"] == "verified" and body["verified_by"]["id"] == author.id
    assert body["verified_at"] is not None
    meeting = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()
    assert meeting["transcript_status"] == "verified" and meeting["verified_by"]["id"] == author.id

    resp = await _edit(client, world, number, 1, "author", text="Hello.")
    assert resp.json()["transcript_status"] == "imported"
    meeting = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()
    assert meeting["transcript_status"] == "imported" and meeting["verified_by"] is None
    actions = [r["action"] for r in (await _history(client, world, number))["items"]]
    assert actions == ["import", "verify", "edit_text", "unverify"]
    verify_row = (await _history(client, world, number))["items"][1]
    assert verify_row["via_api_key"] is False and verify_row["user"]["id"] == author.id


async def test_criterion_6_verify_through_any_api_key_is_403(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    for who in ("author", "agent_for_author", "manager", "deleter"):
        resp = await call(client, world, who, "POST", f"{world.base}{number}/verify/")
        assert resp.status_code == 403, (who, resp.text)
        assert _code(resp) == "api_key_not_allowed"
    meeting = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    assert meeting["transcript_status"] == "imported"
    # A viewer's session has no manage_meetings: 403 as for every write.
    viewer = await client.post(f"{world.base}{number}/verify/", headers=await _session(client, world, "member"))
    assert viewer.status_code == 403 and _code(viewer) == "permission_denied"


async def test_unverify_through_a_key_is_allowed(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    await client.post(f"{world.base}{number}/verify/", headers=await _session(client, world, "author"))
    resp = await call(client, world, "agent_for_author", "DELETE", f"{world.base}{number}/verify/")
    assert resp.status_code == 200 and resp.json()["transcript_status"] == "imported"
    row = (await _history(client, world, number))["items"][-1]
    assert row["action"] == "unverify" and row["on_behalf_of"]["id"] == world.user("author").id


# ---------------------------------------------------------------------------
# Permissions and visibility (criterion 7)
# ---------------------------------------------------------------------------


async def test_criterion_7_permission_matrix(client: AsyncClient, world: World) -> None:
    open_number = await _meeting_with(client, world)
    restricted = await _meeting_with(
        client,
        world,
        ("Alex Kim", SECRET_TEXT),
        ("Alex Kim", "Second line."),
        title="Board call",
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
    )

    def writes(number: int) -> list[tuple[str, str, dict | None]]:
        p = f"{world.base}{number}/passages/1/"
        return [
            ("PATCH", p, {"lock_version": 1, "text": "Changed."}),
            ("POST", f"{p}split/", {"at": 3}),
            ("POST", f"{p}merge/", {"force": True}),
            ("DELETE", p, None),
            ("DELETE", f"{world.base}{number}/verify/", None),
        ]

    # Viewers read the history, cannot write.
    for who in ("member", "participant"):
        assert (await call(client, world, who, "GET", f"{world.base}{open_number}/revisions/")).status_code == 200
        for method, path, body in writes(open_number):
            resp = await call(client, world, who, method, path, json=body)
            assert resp.status_code == 403, (who, method, path, resp.text)
    for method, path, body in writes(restricted):
        resp = await call(client, world, "participant", method, path, json=body)
        assert resp.status_code == 403, (method, path, resp.text)

    # Those who cannot open the restricted meeting get 404 everywhere, with nothing of it in the body.
    for who in ("member", "manager", "issues_only", "outsider", "scoped"):
        history = await call(client, world, who, "GET", f"{world.base}{restricted}/revisions/")
        assert history.status_code == 404 and SECRET_TEXT not in history.text, who
        for method, path, body in writes(restricted):
            resp = await call(client, world, who, method, path, json=body)
            assert resp.status_code == 404, (who, method, path, resp.text)
            assert SECRET_TEXT not in resp.text
    member_session = await _session(client, world, "member")
    resp = await client.post(f"{world.base}{restricted}/verify/", headers=member_session)
    assert resp.status_code == 404

    # Nothing changed, and the participant reads the full history.
    history = await _history(client, world, restricted, "participant")
    assert [r["action"] for r in history["items"]] == ["import"]
    assert (await _passages(client, world, restricted, "participant"))[1]["text"] == SECRET_TEXT


# ---------------------------------------------------------------------------
# On behalf of
# ---------------------------------------------------------------------------


async def _revision_rows(db: AsyncSession, action: str) -> list[PassageRevision]:
    return list(
        (
            await db.execute(
                select(PassageRevision).where(PassageRevision.action == action).order_by(PassageRevision.seq)
            )
        )
        .scalars()
        .all()
    )


async def test_criterion_6_a_persons_own_key_records_that_person(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting_with(client, world)
    assert (await _edit(client, world, number, 1, "author", text="Hello.")).status_code == 200
    row = (await _history(client, world, number))["items"][-1]
    author = world.user("author")
    assert row["user"]["id"] == author.id and row["on_behalf_of"]["id"] == author.id
    assert row["via_api_key"] is True and row["autonomous"] is False
    (stored,) = await _revision_rows(db_session, "edit_text")
    assert stored.api_key_id is not None and stored.on_behalf_of_id == author.id


async def test_an_agent_for_a_permitted_person_records_both(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting_with(client, world)
    resp = await call(
        client, world, "agent_for_author", "POST", f"{world.base}{number}/passages/3/split/", json={"at": 15}
    )
    assert resp.status_code == 200, resp.text
    row = (await _history(client, world, number))["items"][-1]
    assert row["action"] == "split"
    assert row["user"]["id"] == world.user("agent_for_author").id
    assert row["on_behalf_of"]["id"] == world.user("author").id and row["autonomous"] is False
    (stored,) = await _revision_rows(db_session, "split")
    assert stored.on_behalf_of_id == world.user("author").id and stored.api_key_id is not None


async def test_an_agent_whose_person_lacks_manage_meetings_is_refused(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    resp = await _edit(client, world, number, 1, "agent", text="Hello.")
    assert resp.status_code == 403 and _code(resp) == "on_behalf_of_not_permitted"
    resp = await call(client, world, "agent", "DELETE", f"{world.base}{number}/passages/1/")
    assert resp.status_code == 403 and _code(resp) == "on_behalf_of_not_permitted"
    assert [r["action"] for r in (await _history(client, world, number))["items"]] == ["import"]


async def test_an_agent_for_a_non_participant_gets_404_and_an_audited_refusal(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The account is a participant of the restricted meeting; its person is not: 404 (not 403), audited."""
    await forget_audit_throttle()
    restricted = await _meeting_with(
        client,
        world,
        ("Alex Kim", SECRET_TEXT),
        ("Alex Kim", "Second line."),
        visibility="participants",
        participants=[{"user_id": world.user("agent_for_deleter").id}],
    )
    resp = await call(
        client,
        world,
        "agent_for_deleter",
        "PATCH",
        f"{world.base}{restricted}/passages/1/",
        json={"lock_version": 1, "text": "x"},
    )
    assert resp.status_code == 404 and SECRET_TEXT not in resp.text
    history = await call(client, world, "agent_for_deleter", "GET", f"{world.base}{restricted}/revisions/")
    assert history.status_code == 404
    assert (await _passages(client, world, restricted))[1]["text"] == SECRET_TEXT
    refusals = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == "on_behalf_of_refused",
                        SecurityAuditLog.user_id == world.user("agent_for_deleter").id,
                    )
                )
            )
        ).scalars()
    )
    assert refusals and refusals[-1].details["reason"] == "on_behalf_of_not_permitted"
    assert SECRET_TEXT not in str(refusals[-1].details)


async def test_an_autonomous_agent_is_recorded_as_autonomous(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    bot = ServiceAccountFactory.build(login="mrv_bot", display_name="MRV bot", status="active", works_for_id=None)
    db_session.add(bot)
    await db_session.flush()
    role = Role(name="MRV bot editor", permissions=EDITOR, builtin=0, issues_visibility="default")
    db_session.add(role)
    await db_session.flush()
    await join(db_session, bot, world.project, role)
    _key, raw = await ApiKeyService().create_key(db_session, bot.id, "mrv-bot", check_scope_access=False)
    await db_session.commit()
    clear_role_cache(db_session)
    world.keys["bot"] = raw

    number = await _meeting_with(client, world)
    resp = await call(client, world, "bot", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 204, resp.text
    row = (await _history(client, world, number))["items"][-1]
    assert row["action"] == "delete" and row["autonomous"] is True and row["on_behalf_of"] is None
    assert row["user"]["id"] == bot.id
    (stored,) = await _revision_rows(db_session, "delete")
    assert stored.autonomous is True and stored.on_behalf_of_id is None
