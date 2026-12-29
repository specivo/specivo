"""Who may import older history, as whom the job stores it, and that nothing of the file is left or told."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1 import chat_history as routes
from specivo.conversations.models.source import IngestBatch
from specivo.models.auth import ApiKey
from specivo.models.member import Member
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import chat_history_import, conversation_erasure, project_purge
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from specivo.web.history_import_view import import_reason
from tests.integration.browser_session import browser_headers
from tests.integration.chat_world import chat
from tests.integration.erasure_world import account, confirm, preview, tables_holding
from tests.integration.history_world import (
    bring,
    chat_of,
    connected,
    export,
    files,
    imported,
    joined,
    passages,
    queued,
    row_of,
    run_batches,
    said,
    shown,
    texts,
)
from tests.integration.ingest_world import START, build_ingest_world, call, connect, prepare
from tests.integration.meeting_world import World, forget_audit_throttle, join
from tests.integration.project_purge_helpers import request_and_purge

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

MARK = "zanzibar"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_ingest_world(db_session, "CHA")
    await prepare(db_session)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World) -> dict:
    return await connected(client, world)


@pytest.fixture
def by_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_history_import._imports, "DIRECT_MESSAGES", 0)
    monkeypatch.setattr(chat_history_import._imports, "BATCH", 2)


async def audits(db: AsyncSession, event: str = "conversation_history_imported") -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# Who
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tail", ["", "preview/"])
async def test_who_may_not(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, tail: str
) -> None:
    secret = export(said(1, f"The {MARK} code"))
    expected = {"member": 403, "outsider": 404, "other_member": 404, "agent": 403, "agent_for_meeting_only": 404}
    for who, code in expected.items():
        resp = await bring(client, world, source, secret, who, tail)
        assert resp.status_code == code, (who, resp.text)
        assert MARK not in resp.text
    nobody = await client.post(chat(world, source["number"], f"history/{tail}"), content=secret)
    assert nobody.status_code == 401
    assert await passages(db_session, source) == []
    refused = {row.user_id for row in await audits(db_session, "on_behalf_of_refused")}
    assert refused == {world.user("agent").id, world.user("agent_for_meeting_only").id}


async def test_the_access_is_checked_before_the_file_is_read(
    client: AsyncClient, world: World, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(_request: Any) -> bytes:
        raise AssertionError("the body was read")

    monkeypatch.setattr(routes, "_read", never)
    assert (await bring(client, world, source, b"x", "member")).status_code == 403
    assert (await bring(client, world, source, b"x", "outsider")).status_code == 404
    assert (await bring(client, world, source, b"x", "agent")).status_code == 403


async def test_a_chat_for_its_members_only(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    (await chat_of(db_session, source)).access = "members"
    await db_session.commit()
    assert (await bring(client, world, source, export(said(1)), "manager")).status_code == 404
    await imported(client, world, source, said(1, f"The {MARK} code"))
    for who in ("member", "manager", "outsider", "other_member"):
        for path in (chat(world, source["number"]), chat(world, source["number"], "passages/")):
            resp = await call(client, world, who, "GET", path)
            assert (resp.status_code, MARK in resp.text) == (404, False), who
        found = await call(client, world, who, "GET", f"/api/v1/search/?q={MARK}")
        assert MARK not in found.text.replace(f"q={MARK}", "").replace(f'"query":"{MARK}"', ""), who


async def test_only_who_may_import_sees_the_import(client: AsyncClient, world: World, source: dict) -> None:
    await imported(client, world, source, said(1))
    assert (await shown(client, world, source)) is not None
    assert await shown(client, world, source, "member") is None


# ---------------------------------------------------------------------------
# As whom
# ---------------------------------------------------------------------------


async def _autonomous(db: AsyncSession, world: World) -> None:
    """``stranger_bot`` works for nobody; now it may manage conversations."""
    role = await db.scalar(select(Role).where(Role.name.endswith(" Editor")).order_by(Role.id.desc()))
    assert role is not None
    member = await db.scalar(select(Member).where(Member.user_id == world.user("stranger_bot").id))
    assert member is not None
    await db.execute(delete(Member).where(Member.id == member.id))
    await join(db, world.user("stranger_bot"), world.project, role)
    await db.commit()
    clear_role_cache(db)


@pytest.mark.parametrize("queue", [False, True])
async def test_every_batch_says_who_brought_it(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    queue: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if queue:
        monkeypatch.setattr(chat_history_import._imports, "DIRECT_MESSAGES", 0)
    await _autonomous(db_session, world)
    browser = await browser_headers(client, world.user("author").login)
    ways: list[tuple[str, dict[str, str]]] = [
        ("author", {}),
        ("agent_for_author", {}),
        ("stranger_bot", {}),
        ("author", {"Authorization": "", **browser}),
    ]
    for at, (who, headers) in enumerate(ways, start=1):
        resp = await bring(client, world, source, export(said(at)), who, **headers)
        assert resp.status_code == (202 if queue else 200), (who, resp.text)
        await chat_history_import.run(db_session)
    assert len(await passages(db_session, source)) == 4
    batches = (await db_session.scalars(select(IngestBatch).order_by(IngestBatch.id))).all()
    keys = {row.user_id: row.id for row in await db_session.scalars(select(ApiKey))}
    author, agent, alone = (world.user(name).id for name in ("author", "agent_for_author", "stranger_bot"))
    assert [(b.imported_by_id, b.api_key_id, b.on_behalf_of_id, b.autonomous) for b in batches] == [
        (author, keys[author], None, False),
        (agent, keys[agent], author, False),
        (alone, keys[alone], None, True),
        (author, None, None, False),
    ]
    rows = await audits(db_session)
    assert [(r.user_id, r.details.get("on_behalf_of"), r.details.get("autonomous")) for r in rows] == [
        (author, None, None),
        (agent, author, None),
        (alone, None, True),
        (author, None, None),
    ]
    assert ["api_key_id" in r.details for r in rows] == [True, True, True, False]


async def _lose(db: AsyncSession, world: World, what: str) -> None:
    agent = world.user("agent_for_author")
    if what == "the key":
        await db.execute(delete(ApiKey).where(ApiKey.user_id == agent.id))
    elif what == "the key works":
        key = await db.scalar(select(ApiKey).where(ApiKey.user_id == agent.id))
        assert key is not None
        key.is_active = False
    elif what == "the project of the key":
        key = await db.scalar(select(ApiKey).where(ApiKey.user_id == agent.id))
        assert key is not None
        key.scopes = {"projects": [world.other.id]}
    elif what == "the account":
        agent.status = "deactivated"
    elif what == "the person":
        world.user("author").status = "deactivated"
    elif what == "the same person":
        agent.works_for_id = world.user("deleter").id
    elif what == "the permission of the person":
        await db.execute(delete(Member).where(Member.user_id == world.user("author").id))
    elif what == "the module":
        await db.execute(
            delete(EnabledModule).where(
                EnabledModule.project_id == world.project.id, EnabledModule.name == "conversations"
            )
        )
    await db.commit()
    db.expire_all()
    clear_role_cache(db)


@pytest.mark.parametrize(
    "what",
    [
        "the key",
        "the key works",
        "the project of the key",
        "the account",
        "the person",
        "the same person",
        "the permission of the person",
        "the module",
    ],
)
async def test_the_job_stops_when_they_may_not_any_more(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None, what: str
) -> None:
    import_id = await queued(client, world, source, *(said(n) for n in range(1, 6)), who="agent_for_author")
    await run_batches(db_session, 1)
    await _lose(db_session, world, what)
    await chat_history_import.run(db_session)
    row = await row_of(db_session, import_id)
    assert (row.state, row.counts) == ("failed", {"stored": 2}), row.error
    assert row.error and import_reason(row.error), row.error
    assert await files(db_session) == 0
    assert await texts(db_session, source) == ["Message 1", "Message 2"]


async def test_the_job_stops_when_the_chat_is_paused_or_the_person_is_gone(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    import_id = await queued(client, world, source, *(said(n) for n in range(1, 6)))
    await run_batches(db_session, 1)
    (await chat_of(db_session, source)).status = "paused"
    await db_session.commit()
    await chat_history_import.run(db_session)
    row = await row_of(db_session, import_id)
    assert (row.error, await files(db_session), len(await passages(db_session, source))) == (
        "conversation_paused",
        0,
        2,
    )
    (await chat_of(db_session, source)).status = "active"
    await db_session.commit()
    await db_session.refresh(world.project)
    second = await queued(client, world, source, said(6), who="manager")
    await db_session.execute(text("UPDATE conv.history_imports SET user_id = NULL WHERE id = :i"), {"i": second})
    await db_session.commit()
    await chat_history_import.run(db_session)
    row = await row_of(db_session, second)
    assert (row.error, await files(db_session)) == ("account_missing", 0)


async def test_a_changed_password_ends_an_import_from_the_browser(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    author = world.user("author")
    browser = {"Authorization": "", **await browser_headers(client, author.login)}
    resp = await bring(client, world, source, export(said(1), said(2), said(3)), **browser)
    assert resp.status_code == 202, resp.text
    await run_batches(db_session, 1)
    await db_session.execute(update(User).where(User.id == author.id).values(password_changed_at=datetime.now(UTC)))
    await db_session.commit()
    await chat_history_import.run(db_session)
    row = await row_of(db_session, resp.json()["id"])
    assert (row.error, await files(db_session)) == ("password_changed", 0)
    assert len(await passages(db_session, source)) == 2


async def test_deleting_an_account_or_a_key_is_noted_on_the_import(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    import_id = await queued(client, world, source, said(1), who="agent_for_author")
    await db_session.execute(delete(ApiKey).where(ApiKey.user_id == world.user("agent_for_author").id))
    await db_session.execute(delete(User).where(User.id == world.user("agent_for_author").id))
    await db_session.commit()
    row = await row_of(db_session, import_id)
    assert (row.user_id, row.api_key_id, row.through_key) == (None, None, True)


# ---------------------------------------------------------------------------
# Erasure and deletion meanwhile
# ---------------------------------------------------------------------------


def _files_of_two(count: int = 6) -> list[dict[str, Any]]:
    """Every second message is the client's, and says and is signed with the marker."""
    return [
        said(n, f"The {MARK} words {n}", **{"from": f"Dana {MARK}"}) if n % 2 else said(n, by=777)
        for n in range(1, count + 1)
    ]


@pytest.mark.parametrize("block", [False, True])
async def test_an_erasure_ends_the_import_and_nothing_of_the_person_comes_back(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None, block: bool
) -> None:
    import_id = await queued(client, world, source, *_files_of_two())
    await run_batches(db_session, 1)
    assert "conv.history_import_files" not in await tables_holding(db_session, MARK)  # bytes are not searched as text
    assert await files(db_session) == 1
    asked = await preview(client, world, accounts=[account(source, "501")], block=block)
    started = await confirm(client, world, asked["id"])
    assert started.status_code == 202, started.text
    row = await row_of(db_session, import_id)
    assert (row.state, row.error, await files(db_session)) == ("cancelled", "erasure", 0)
    await chat_history_import.run(db_session)
    await conversation_erasure.run(db_session)
    await chat_history_import.run(db_session)
    assert await tables_holding(db_session, MARK) == []
    assert len(await passages(db_session, source)) == 2
    [ended] = await audits(db_session)
    assert (ended.details["state"], ended.user_id) == ("cancelled", world.user("author").id)


async def test_an_import_into_another_chat_of_the_source_ends_too(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    """The person never wrote in the other chat, but its file may hold them all the same."""
    await imported_directly(client, world, db_session, source)
    other = int((await connect(client, world, source, chat_id="-1005", access="project"))["ref"].rpartition("/")[2])
    await db_session.execute(
        text("UPDATE conv.conversations SET external_chat_id = '-1000000000005' WHERE external_chat_id = '-1005'")
    )
    await db_session.commit()
    resp = await bring(client, world, {"number": other}, export(*_files_of_two(), id=5))
    assert resp.status_code == 202, resp.text
    asked = await preview(client, world, accounts=[account(source, "501")])
    assert (await confirm(client, world, asked["id"])).status_code == 202
    assert (await row_of(db_session, resp.json()["id"])).state == "cancelled"
    # While the erasure works, the block holds, so an import may start; when it ends, what waits goes.
    again = await bring(client, world, {"number": other}, export(*_files_of_two(), id=5))
    assert again.status_code == 202, again.text
    await conversation_erasure.run(db_session)
    assert ((await row_of(db_session, again.json()["id"])).state, await files(db_session)) == ("cancelled", 0)
    assert await tables_holding(db_session, MARK) == []


async def imported_directly(client: AsyncClient, world: World, db: AsyncSession, source: dict) -> None:
    await queued(client, world, source, said(1, f"The {MARK} words"))
    await chat_history_import.run(db)


async def test_no_import_starts_while_or_just_after_a_person_is_erased(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    await imported(client, world, source, *_files_of_two(2))
    asked = await preview(client, world, accounts=[account(source, "501")])
    real = routes._read

    async def slow(request: Any) -> bytes:
        """The erasure is confirmed and carried out while the file is on its way."""
        content = await real(request)
        assert (await confirm(client, world, asked["id"])).status_code == 202
        await conversation_erasure.run(db_session)
        return content

    monkeypatch.setattr(routes, "_read", slow)
    late = await bring(client, world, source, export(*_files_of_two(4)))
    assert (late.status_code, late.json()["errors"][0]["code"]) == (409, "erasure_running")
    assert await tables_holding(db_session, MARK) == []
    monkeypatch.setattr(routes, "_read", real)
    # A new erasure that only started: the chat is being worked on.
    asked = await preview(client, world, accounts=[account(source, "777")])
    assert (await confirm(client, world, asked["id"])).status_code == 202
    busy = await bring(client, world, source, export(said(9)))
    assert (busy.status_code, busy.json()["errors"][0]["code"]) == (409, "erasure_running")


async def test_a_project_deleted_meanwhile_keeps_nothing(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    by_job: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    import_id = await queued(client, world, source, *_files_of_two())
    await run_batches(db_session, 1)
    await db_session.refresh(world.project)
    await request_and_purge(db_session, world.project, world.user("admin"))
    assert await chat_history_import.run(db_session) == 0
    assert (await db_session.execute(text("SELECT count(*) FROM conv.history_imports"))).scalar_one() == 0
    assert import_id
    assert await files(db_session) == 0
    assert "conv.passages" not in await tables_holding(db_session, MARK)


async def test_the_job_stops_once_the_deletion_of_the_project_was_asked_for(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    by_job: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    import_id = await queued(client, world, source, *_files_of_two())
    await run_batches(db_session, 1)
    await db_session.refresh(world.project)
    await project_purge.request_purge(db_session, world.project, world.user("admin"), None)
    await db_session.commit()
    clear_role_cache(db_session)
    await chat_history_import.run(db_session)
    row = await row_of(db_session, import_id)
    assert (row.state, row.counts, await files(db_session)) == ("failed", {"stored": 2}, 0)


# ---------------------------------------------------------------------------
# What is told
# ---------------------------------------------------------------------------


async def test_the_preview_shows_the_file_and_stores_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(4))
    (await chat_of(db_session, source)).retention_floor = START + timedelta(minutes=3)
    await db_session.commit()
    many = [said(n, by=777 if n > 28 else 501) for n in range(1, 31)]
    resp = await bring(client, world, source, export(*many, joined(40)), tail="preview/")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "private, no-store"
    body = resp.json()
    assert (body["ok"], body["messages"], body["skipped"]) == (True, 30, {"service": 1})
    assert (body["already_stored"], body["too_early"]) == (1, 2)
    assert datetime.fromisoformat(body["stored_from"]) == START + timedelta(minutes=3)
    assert (body["people_count"], body["people"]) == (
        2,
        [{"name": "Dana Wong", "messages": 28}, {"name": "Sam Lee", "messages": 2}],
    )
    assert [m["text"] for m in body["sample"]] == [f"Message {n}" for n in range(1, 21)]
    assert datetime.fromisoformat(body["last_at"]) == START + timedelta(minutes=30)
    assert "501" not in str(body["people"])
    assert len(await passages(db_session, source)) == 1
    # And the import does what the preview said.
    done = await imported(client, world, source, *many)
    assert done["counts"] == {"duplicate": 1, "too_old_for_retention": 2, "stored": 27}


async def test_no_words_and_no_names_in_logs_audit_and_errors(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    by_job: None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    names = {"from": f"Dana {MARK}"}
    answers = [
        await bring(client, world, source, export(said(1, f"{MARK} {{", **names))[:-9]),
        await bring(client, world, source, export(said(1, {MARK: MARK}, **names))),
        await bring(client, world, source, export(said(1, MARK, from_id=MARK, **names)), tail="preview/"),
        await bring(client, world, source, export(said(1, MARK, **names), type=MARK, name=MARK)),
    ]
    assert [resp.status_code for resp in answers] == [422, 422, 200, 422]
    assert not any(MARK in resp.text for resp in answers)
    import_id = await queued(client, world, source, *_files_of_two())
    await run_batches(db_session, 1)
    real = chat_history_import._imports.take

    async def bad_row(session: AsyncSession, *args: Any) -> bool:
        await session.execute(text("SELECT CAST(:words AS integer)"), {"words": args[1][0].text})
        return await real(session, *args)

    monkeypatch.setattr(chat_history_import._imports, "take", bad_row)
    for _try in range(chat_history_import.MAX_ATTEMPTS):
        await chat_history_import.run(db_session)
    row = await row_of(db_session, import_id)
    assert row.state == "failed"
    assert MARK not in f"{row.error} {row.counts}"
    rows = await audits(db_session)
    assert rows and rows[-1].details["counts"] == {"stored": 2}
    assert MARK not in " ".join(str(r.details) for r in rows)
    assert MARK not in caplog.text


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


async def test_the_body_is_the_file_and_not_too_large(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    form = await bring(client, world, source, b"x", **{"Content-Type": "text/plain"})
    assert (form.status_code, form.json()["errors"][0]["code"]) == (415, "unsupported_media_type")
    monkeypatch.setattr(routes, "CHAT_EXPORT_MAX_BYTES", 200)
    for tail in ("", "preview/"):
        large = await bring(client, world, source, export(said(1)), tail=tail)
        assert (large.status_code, large.json()["errors"][0]["code"]) == (413, "file_too_large")
    assert await passages(db_session, source) == []


async def test_one_large_file_at_a_time(
    client: AsyncClient, world: World, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes, "TRANSCRIPT_LARGE_PARSE_BYTES", 10)
    monkeypatch.setattr(routes._Large, "held", True)
    busy = await bring(client, world, source, export(said(1)))
    assert (busy.status_code, busy.json()["errors"][0]["code"]) == (503, "history_busy")
    assert busy.headers["retry-after"]
    routes._Large.held = False
    broken = await bring(client, world, source, b"no export at all")
    assert broken.status_code == 422
    assert routes._Large.held is False
    await imported(client, world, source, said(1))


async def test_a_key_revoked_while_the_file_arrives(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = routes._read

    async def slow(request: Any) -> bytes:
        content = await real(request)
        await db_session.execute(delete(ApiKey).where(ApiKey.user_id == world.user("author").id))
        await db_session.commit()
        return content

    monkeypatch.setattr(routes, "_read", slow)
    resp = await bring(client, world, source, export(said(1)))
    assert resp.status_code == 401
    assert await passages(db_session, source) == []
