"""Passage times follow a reschedule while rows stay in their month; a redaction keeps its rows in one month.

A passage's ``occurred_at`` is the meeting's start plus its offset, so moving
the meeting moves every passage's time (one ``UPDATE``), while the ids, and
so the month partitions the rows were stored in, stay: a row's partition
month is the month it was stored in. A redaction writes its own rows in the
month of its passage and moves a hidden row of another month into it, so no
history row points across a month boundary (which would keep a month in the
default partition and refuse its drop), and dropping an older month under
retention never takes the redaction of a passage it leaves.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.ids import month_of
from specivo.conversations.models.passage import Passage, PassageRedaction, PassageRevision, PassageRevisionOriginal
from specivo.testing.factories.user import TEST_PASSWORD
from tests.integration.conversation_helpers import import_transcript, meeting_row
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

START = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
#: Two minutes before the end of May (UTC): the first cue is in May, the others in June.
MONTH_END = datetime(2026, 5, 31, 23, 59, 58, tzinfo=UTC)
#: Six hundred milliseconds before the end of May: a split of the first cue at 800 ms lands in June.
SPLIT_START = datetime(2026, 5, 31, 23, 59, 59, 400000, tzinfo=UTC)
VTT = (
    b"WEBVTT\n\n"
    b"00:00:00.000 --> 00:00:01.000\n<v Alex Kim>The vault code is 4417.</v>\n\n"
    b"00:00:04.000 --> 00:00:06.000\n<v Priya Nair>Noted, I will rotate it.</v>\n\n"
    b"00:00:08.000 --> 00:00:09.000\n<v Alex Kim>We ship Friday.</v>\n\n"
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "CHM")


async def _meeting(client: AsyncClient, world: World, starts_at: datetime) -> int:
    body = await create_meeting(client, world, starts_at=starts_at.isoformat(), timezone="UTC")
    number = int(body["number"])
    await import_transcript(client, world, number, VTT)
    return number


async def _passages(db: AsyncSession, conversation_id: int) -> list[tuple[uuid.UUID, datetime, str]]:
    """(id, occurred_at, partition) of each passage, in reading order."""
    rows = await db.execute(
        text(
            "SELECT id, occurred_at, tableoid::regclass::text FROM conv.passages"
            " WHERE conversation_id = :c ORDER BY position"
        ),
        {"c": conversation_id},
    )
    return [(r[0], r[1], r[2]) for r in rows.all()]


async def _reschedule(client: AsyncClient, world: World, db: AsyncSession, number: int, to: datetime) -> None:
    meeting = await meeting_row(db, world, number)
    body = {"lock_version": meeting.lock_version, "starts_at": to.isoformat(), "ends_at": None, "timezone": "UTC"}
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/", json=body)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    "to",
    [
        pytest.param(START + timedelta(days=7), id="within-the-month"),
        pytest.param(datetime(2027, 2, 15, 9, 0, tzinfo=UTC), id="across-months"),
        pytest.param(datetime(2041, 3, 1, 9, 0, tzinfo=UTC), id="into-a-month-without-partitions"),
    ],
)
async def test_a_reschedule_moves_the_passage_times_and_leaves_the_rows_where_they_were(
    client: AsyncClient, world: World, db_session: AsyncSession, to: datetime
) -> None:
    number = await _meeting(client, world, START)
    conversation_id = (await meeting_row(db_session, world, number)).conversation_id
    before = await _passages(db_session, conversation_id)
    assert [at for _id, at, _home in before] == [START, START + timedelta(seconds=4), START + timedelta(seconds=8)]

    await _reschedule(client, world, db_session, number, to)

    after = await _passages(db_session, conversation_id)
    assert [at for _id, at, _home in after] == [to, to + timedelta(seconds=4), to + timedelta(seconds=8)]
    # Same ids, same partitions: the month a row was stored in, not the month its time now says.
    assert [(pid, home) for pid, _at, home in after] == [(pid, home) for pid, _at, home in before]
    # Reads by the meeting's new time see the passages there.
    listed = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert [p["number"] for p in listed.json()["items"]] == [1, 2, 3]


async def test_a_reschedule_moves_only_that_meetings_passages(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    moved = await _meeting(client, world, START)
    kept = await _meeting(client, world, START)
    kept_id = (await meeting_row(db_session, world, kept)).conversation_id
    before = await _passages(db_session, kept_id)

    await _reschedule(client, world, db_session, moved, START + timedelta(hours=3))

    assert await _passages(db_session, kept_id) == before


async def _history_months(db: AsyncSession, conversation_id: int) -> set[tuple[str, object]]:
    """Every row of the conversation's redactions and the rows they hid, with its month."""
    redactions = list(
        await db.scalars(select(PassageRedaction).where(PassageRedaction.conversation_id == conversation_id))
    )
    originals = list(
        await db.scalars(
            select(PassageRevisionOriginal).where(PassageRevisionOriginal.conversation_id == conversation_id)
        )
    )
    months = {("redaction", month_of(r.id)) for r in redactions}
    months |= {("redact row", month_of(r.revision_id)) for r in redactions}
    months |= {("hidden row", month_of(o.revision_id)) for o in originals}
    return months


async def test_a_redaction_across_the_end_of_a_month_keeps_every_row_in_one_month(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, MONTH_END)
    conversation_id = (await meeting_row(db_session, world, number)).conversation_id
    passages = await _passages(db_session, conversation_id)
    assert [month_of(pid).month for pid, _at, _home in passages] == [5, 6, 6]
    # Passage 2 (June) is edited, then merged into passage 1 (May): its lineage spans both months.
    listed = (await call(client, world, "author", "GET", f"{world.base}{number}/passages/")).json()["items"]
    two = next(p for p in listed if p["number"] == 2)
    edit = {"lock_version": two["lock_version"], "text": "Noted, I will rotate code 4417."}
    assert (await call(client, world, "author", "PATCH", f"{world.base}{number}/passages/2/", json=edit)).is_success
    assert (
        await call(client, world, "author", "POST", f"{world.base}{number}/passages/1/merge/", json={"force": True})
    ).is_success
    edit_row = await db_session.scalar(
        select(PassageRevision).where(
            PassageRevision.conversation_id == conversation_id, PassageRevision.action == "edit_text"
        )
    )
    assert edit_row is not None and month_of(edit_row.id).month == 6
    edit_seq = edit_row.seq

    login = await client.post(
        "/api/v1/auth/login/", json={"login": world.user("author").login, "password": TEST_PASSWORD}
    )
    signed_in = {"Authorization": f"Bearer {login.json()['access_token']}"}  # only a person redacts
    resp = await client.post(f"{world.base}{number}/passages/1/redact/", json={}, headers=signed_in)
    assert resp.status_code == 200, resp.text

    months = await _history_months(db_session, conversation_id)
    assert {kind for kind, _month in months} == {"redaction", "redact row", "hidden row"}
    assert len({month for _kind, month in months}) == 1, months
    # The June edit was moved into the redaction's month: a new id, the same place in the history.
    moved = await db_session.scalar(
        select(PassageRevision)
        .where(PassageRevision.conversation_id == conversation_id, PassageRevision.seq == edit_seq)
        .execution_options(populate_existing=True)
    )
    assert moved is not None and moved.action == "edit_text"
    assert {month_of(moved.id)} == {month for _kind, month in months}
    assert (await conversations.blocked_partition_months(db_session, used=["meeting"])) == {}
    # The history still reads in order, and the passage still reads.
    history = (await call(client, world, "author", "GET", f"{world.base}{number}/revisions/")).json()["items"]
    assert history
    assert await db_session.scalar(select(Passage.id).where(Passage.conversation_id == conversation_id).limit(1))


def _month_floor(at: datetime) -> uuid.UUID:
    """The smallest UUID v7 of *at*'s millisecond: every id below it is older."""
    return uuid.UUID(int=int(at.timestamp() * 1000) << 80)


async def test_a_redaction_of_a_split_passage_survives_the_drop_of_the_older_month(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, SPLIT_START)
    conversation_id = (await meeting_row(db_session, world, number)).conversation_id
    base = f"{world.base}{number}/passages"
    one = next(p for p in (await call(client, world, "author", "GET", f"{base}/")).json()["items"] if p["number"] == 1)
    edit = {"lock_version": one["lock_version"], "text": "The vault code is 4417, rotate it."}
    assert (await call(client, world, "author", "PATCH", f"{base}/1/", json=edit)).is_success  # a May row
    split = await call(client, world, "author", "POST", f"{base}/1/split/", json={"at": 9, "at_ms": 800})
    assert split.is_success, split.text
    passages = await _passages(db_session, conversation_id)
    second_id = passages[1][0]
    assert (month_of(passages[0][0]).month, month_of(second_id).month) == (5, 6)
    second = await db_session.scalar(select(Passage.number).where(Passage.id == second_id))

    login = await client.post(
        "/api/v1/auth/login/", json={"login": world.user("author").login, "password": TEST_PASSWORD}
    )
    signed_in = {"Authorization": f"Bearer {login.json()['access_token']}"}
    resp = await client.post(f"{base}/{second}/redact/", json={}, headers=signed_in)
    assert resp.status_code == 200, resp.text
    june = month_of(second_id)
    assert {month for _kind, month in await _history_months(db_session, conversation_id)} == {june}

    # Retention drops May: every row of the conversation stored before June goes.
    floor = _month_floor(datetime(2026, 6, 1, tzinfo=UTC))
    for table in ("passage_revisions", "passage_redactions", "passages"):
        await db_session.execute(
            text(f"DELETE FROM conv.{table} WHERE conversation_id = :c AND id < :floor"),
            {"c": conversation_id, "floor": floor},
        )
    redaction = await db_session.scalar(
        select(PassageRedaction).where(
            PassageRedaction.conversation_id == conversation_id, PassageRedaction.passage_number == second
        )
    )
    assert redaction is not None  # the June passage is still recorded as hidden
    kept = await db_session.scalars(
        select(PassageRevisionOriginal.old_text).where(PassageRevisionOriginal.redaction_id == redaction.id)
    )
    assert any("4417" in (t or "") for t in kept)  # and the May edit it hid went along into June


def _backfill_module():
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0159_meeting_passage_times_follow_reschedule.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0159", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_backfill_sets_times_of_a_meeting_rescheduled_before_the_upgrade(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, START)
    conversation_id = (await meeting_row(db_session, world, number)).conversation_id
    kept = await _meeting(client, world, START)
    kept_id = (await meeting_row(db_session, world, kept)).conversation_id
    kept_before = await _passages(db_session, kept_id)
    # A passage without an offset keeps whatever time it has: nothing proves it came from the start.
    untimed_at = datetime(2026, 12, 3, 11, 30, tzinfo=UTC)
    await db_session.execute(
        text(
            "UPDATE conv.passages SET start_ms = NULL, end_ms = NULL, occurred_at = :at"
            " WHERE conversation_id = :c AND number = 3"
        ),
        {"at": untimed_at, "c": conversation_id},
    )
    # As an older version left it: the meeting moved, its passages kept the old times.
    moved_to = datetime(2027, 1, 20, 14, 0, tzinfo=UTC)
    await db_session.execute(
        text("UPDATE meetings SET starts_at = :at, ends_at = NULL WHERE conversation_id = :c"),
        {"at": moved_to, "c": conversation_id},
    )
    before = await _passages(db_session, conversation_id)

    changed = await db_session.run_sync(lambda session: _backfill_module().backfill(session.connection()))

    after = await _passages(db_session, conversation_id)
    assert changed >= 2
    assert [at for _id, at, _home in after] == [moved_to, moved_to + timedelta(seconds=4), untimed_at]
    assert [(pid, home) for pid, _at, home in after] == [(pid, home) for pid, _at, home in before]
    assert await _passages(db_session, kept_id) == kept_before  # a meeting never moved: nothing written
    assert await db_session.run_sync(lambda session: _backfill_module().backfill(session.connection())) == 0
