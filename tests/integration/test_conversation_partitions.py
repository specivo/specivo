"""Conversation partitions against PostgreSQL: created ahead per kind, split out of the default, dropped by month.

Serial: the DDL locks the shared passage tables. Each test runs in a
transaction of its own that is rolled back, so the tables it creates or
drops come back as they were (as in ``test_audit_partitions.py``). Dates are
explicit and far from today (2031, and five years before it), so no real
partition is in the way and the tests keep their meaning next month.

Kind ``chat`` has no partitions on a fresh database (only ``meeting`` is
created by the migrations), so these tests also cover creating a kind's list
partitions. Every check of a partition puts a row in its range and reads
where it landed.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.source import Source
from specivo.conversations.services import partitions as partitions_module
from specivo.core import partitioning
from specivo.core.partitioning import PartitionBlockedError, PartitionsBusyError
from specivo.core.redis import get_redis
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import conversation_partitions
from specivo.tasks import _async, cleanup
from specivo.tasks.partition_management import ensure_partitions, known_partitioned_tables
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

TODAY = date(2031, 5, 10)
AHEAD = [(2031, 5), (2031, 6), (2031, 7), (2031, 8)]
OLD = datetime(2026, 5, 14, 9, 30, tzinfo=UTC)  # five years before TODAY
TABLES = (
    "passages",
    "passage_revisions",
    "passage_redactions",
    "passage_revision_originals",
    "passage_attachments",
    "passage_reactions",
    "passage_chunks",
    "passage_embeddings",
)


@pytest_asyncio.fixture
async def session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with db_engine.connect() as conn:
        transaction = await conn.begin()
        try:
            yield AsyncSession(bind=conn, expire_on_commit=False)
        finally:
            await transaction.rollback()


async def _conversation(session: AsyncSession, kind: str = "chat") -> int:
    return int(
        await session.scalar(
            text(
                "INSERT INTO conv.conversations (project_id, kind, number, lock_version)"
                " VALUES (987654, :kind, (SELECT coalesce(max(number), 0) + 1 FROM conv.conversations), 1)"
                " RETURNING id"
            ),
            {"kind": kind},
        )
    )


async def _passage(
    session: AsyncSession,
    conversation_id: int,
    at: datetime,
    kind: str = "chat",
    *,
    passage_id: uuid.UUID | None = None,
) -> uuid.UUID:
    passage_id = passage_id or uuid7_at(at)
    await session.execute(
        text(
            "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at,"
            " text_origin, text, lock_version)"
            " VALUES (:kind, :id, :c, 987654, (SELECT coalesce(max(number), 0) + 1 FROM conv.passages"
            " WHERE conversation_id = :c), 1, :at, 'typed', 'Hello there', 1)"
        ),
        {"kind": kind, "id": passage_id, "c": conversation_id, "at": at},
    )
    return passage_id


async def _history(
    session: AsyncSession, conversation_id: int, at: datetime, kind: str = "chat"
) -> dict[str, uuid.UUID]:
    """A revision, a redaction of it and the hidden original, all in *at*'s month; their ids."""
    ids = {"revision": uuid7_at(at), "redact": uuid7_at(at), "redaction": uuid7_at(at)}
    for key in ("revision", "redact"):
        await session.execute(
            text(
                "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action, old_text)"
                " VALUES (:kind, :id, :c, 1, 'edit_text', 'Hello')"
            ),
            {"kind": kind, "id": ids[key], "c": conversation_id},
        )
    await session.execute(
        text(
            'INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start, "end",'
            " text)"
            " VALUES (:kind, :id, :c, 1, :rev, 0, 6, 'secret')"
        ),
        {"kind": kind, "id": ids["redaction"], "c": conversation_id, "rev": ids["redact"]},
    )
    await session.execute(
        text(
            "INSERT INTO conv.passage_revision_originals (kind, revision_id, conversation_id, redaction_id, old_text)"
            " VALUES (:kind, :rev, :c, :red, 'Hello')"
        ),
        {"kind": kind, "rev": ids["revision"], "c": conversation_id, "red": ids["redaction"]},
    )
    return ids


async def _extras(session: AsyncSession, chat: int, passage: uuid.UUID) -> None:
    """An attachment of *passage* and a reaction to it."""
    speaker = await session.scalar(
        text(
            "INSERT INTO conv.speakers (conversation_id, label, label_normalized) VALUES (:c, 'Dana', 'dana')"
            " RETURNING id"
        ),
        {"c": chat},
    )
    await session.execute(
        text(
            "INSERT INTO conv.passage_attachments (kind, passage_id, position, conversation_id, attachment_kind, text)"
            " VALUES ('chat', :p, 1, :c, 'voice', 'The gate')"
        ),
        {"p": passage, "c": chat},
    )
    await session.execute(
        text(
            "INSERT INTO conv.passage_reactions (kind, passage_id, speaker_id, emoji, conversation_id, changed_at)"
            " VALUES ('chat', :p, :s, 'ok', :c, :at)"
        ),
        {"p": passage, "s": speaker, "c": chat, "at": OLD},
    )


async def _home(session: AsyncSession, table: str, column: str, value: uuid.UUID) -> str | None:
    """The partition holding the row of *table* whose *column* is *value* (None: no such row)."""
    return await session.scalar(
        text(f"SELECT tableoid::regclass::text FROM conv.{table} WHERE {column} = :v"),  # test constants
        {"v": value},
    )


async def _homes(session: AsyncSession, ids: dict[str, uuid.UUID]) -> dict[str, str | None]:
    return {
        "revision": await _home(session, "passage_revisions", "id", ids["revision"]),
        "redaction": await _home(session, "passage_redactions", "id", ids["redaction"]),
        "original": await _home(session, "passage_revision_originals", "revision_id", ids["revision"]),
    }


async def ensure_conversation_partitions(session: AsyncSession, **kwargs: object) -> dict[str, list[str]]:
    """The run, with only the month partitions it created per kind (the list levels are checked apart)."""
    created = await conversations.ensure_partitions(session, **kwargs)  # type: ignore[arg-type]
    months = {kind: [n for n in names if re.search(r"_\d{4}_\d{2}$", n)] for kind, names in created.items()}
    return {kind: names for kind, names in months.items() if names}


def _chat_group() -> partitioning.SiblingGroup:
    return next(g for g in conversations.partition_groups() if g.key == "conv.chat")


async def _exists(session: AsyncSession, name: str) -> bool:
    return await partitioning.exists(session, name)


async def _children(session: AsyncSession, kind: str) -> list[str]:
    return list(
        (
            await session.scalars(
                text(
                    "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent IN"
                    " (SELECT to_regclass(n) FROM unnest(CAST(:names AS text[])) AS n) ORDER BY 1"
                ),
                {"names": [f"conv.{table}_{kind}" for table in TABLES]},
            )
        ).all()
    )


# ---------------------------------------------------------------------------
# Created ahead
# ---------------------------------------------------------------------------


async def test_a_kind_in_use_gets_its_list_partitions_and_the_current_month_and_three_ahead(
    session: AsyncSession,
) -> None:
    chat = await _conversation(session)

    created = await ensure_conversation_partitions(session, today=TODAY)

    expected = [f"conv.{table}_chat_{y}_{m:02d}" for y, m in AHEAD for table in TABLES]
    assert created["chat"] == expected
    assert "email" not in created  # no month for a kind not in use
    for table in TABLES:
        assert await _exists(session, f"conv.{table}_chat_default")
    # A row of each month lands in that month's partition, in every sibling.
    for year, month in AHEAD:
        at = datetime(year, month, 3, 12, 0, tzinfo=UTC)
        passage = await _passage(session, chat, at)
        assert await _home(session, "passages", "id", passage) == f"conv.passages_chat_{year}_{month:02d}"
        homes = await _homes(session, await _history(session, chat, at))
        suffix = f"chat_{year}_{month:02d}"
        assert homes == {
            "revision": f"conv.passage_revisions_{suffix}",
            "redaction": f"conv.passage_redactions_{suffix}",
            "original": f"conv.passage_revision_originals_{suffix}",
        }
    # The month after the window still lands in the default partition.
    later = await _passage(session, chat, datetime(2031, 9, 1, tzinfo=UTC))
    assert await _home(session, "passages", "id", later) == "conv.passages_chat_default"


async def test_a_second_run_changes_nothing(session: AsyncSession) -> None:
    await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)
    before = await _children(session, "chat")

    assert await conversations.ensure_partitions(session, today=TODAY) == {}
    assert await _children(session, "chat") == before


async def test_a_table_that_joined_the_group_later_gets_the_months_the_others_have(session: AsyncSession) -> None:
    await _conversation(session)
    await conversations.ensure_partitions(session, months_ahead=0, today=OLD.date())
    await session.execute(text("DROP TABLE conv.passage_embeddings_chat_2026_05"))
    created = await ensure_conversation_partitions(session, months_ahead=0, today=TODAY)
    assert [name for name in created["chat"] if "2026_05" in name] == ["conv.passage_embeddings_chat_2026_05"]


async def test_the_month_boundary_in_december_rolls_into_january(session: AsyncSession) -> None:
    chat = await _conversation(session)

    created = await ensure_conversation_partitions(session, months_ahead=1, today=date(2031, 12, 31))

    assert "conv.passages_chat_2032_01" in created["chat"]
    last_ms = await _passage(session, chat, datetime(2031, 12, 31, 23, 59, 59, 999000, tzinfo=UTC))
    first_ms = await _passage(session, chat, datetime(2032, 1, 1, tzinfo=UTC))
    assert await _home(session, "passages", "id", last_ms) == "conv.passages_chat_2031_12"
    assert await _home(session, "passages", "id", first_ms) == "conv.passages_chat_2032_01"


async def test_a_kind_without_a_conversation_gets_its_empty_list_partitions_but_no_month(
    session: AsyncSession,
) -> None:
    created = await conversations.ensure_partitions(session, today=TODAY)

    assert created["email"] == [
        name for table in TABLES for name in (f"conv.{table}_email", f"conv.{table}_email_default")
    ]
    assert await _children(session, "email") == sorted(f"conv.{table}_email_default" for table in TABLES)
    # The first email conversation can store passages at once (in the default until the next run).
    email = await _conversation(session, "email")
    passage = await _passage(session, email, datetime(2031, 5, 20, tzinfo=UTC), kind="email")
    assert await _home(session, "passages", "id", passage) == "conv.passages_email_default"
    # PostgreSQL 17 added identity inheritance for direct partition inserts.
    # Older majors generate the sequence value when the insert names the root,
    # which is the way the application writes revisions.
    server_version = await session.scalar(text("SELECT current_setting('server_version_num')::integer"))
    target = "conv.passage_revisions_email_default" if server_version >= 170000 else "conv.passage_revisions"
    result = await session.execute(
        text(
            f"INSERT INTO {target} (kind, id, conversation_id, action)"
            " VALUES ('email', :id, :c, 'import') RETURNING seq, tableoid::regclass::text"
        ),
        {"id": uuid7_at(datetime(2031, 5, 20, tzinfo=UTC)), "c": email},
    )
    seq, relation = result.one()
    assert seq > 0
    assert relation == "conv.passage_revisions_email_default"


async def test_a_source_puts_chats_in_use_and_gives_the_batches_months(session: AsyncSession) -> None:
    assert "ingest_batches" not in await conversations.ensure_partitions(session, today=TODAY)
    await session.execute(
        text("INSERT INTO conv.sources (kind, name, lock_version) VALUES ('telegram', 'Harbour bot', 1)")
    )
    meeting = await _conversation(session, "meeting")
    batch = await session.scalar(
        text(
            "INSERT INTO conv.ingest_batches (received_at, conversation_id, mode, events, autonomous)"
            " VALUES (:at, :c, 'live', 1, true) RETURNING id"
        ),
        {"at": OLD, "c": meeting},
    )
    home = text("SELECT tableoid::regclass::text FROM conv.ingest_batches WHERE id = :b")
    assert await session.scalar(home, {"b": batch}) == "conv.ingest_batches_default"

    created = await conversations.ensure_partitions(session, today=TODAY)

    assert f"conv.passages_chat_{AHEAD[0][0]}_{AHEAD[0][1]:02d}" in created["chat"]
    assert sorted(created["ingest_batches"]) == sorted(
        f"conv.ingest_batches_{year}_{month:02d}" for year, month in [(OLD.year, OLD.month), *AHEAD]
    )
    assert await session.scalar(home, {"b": batch}) == "conv.ingest_batches_2026_05"
    # The moved row still goes with its conversation.
    await session.execute(text("DELETE FROM conv.conversations WHERE id = :c"), {"c": meeting})
    assert await session.scalar(home, {"b": batch}) is None


async def test_a_lock_timeout_skips_that_month_and_creates_the_others(
    session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(partitions_module, "LOCK_TIMEOUT", "200ms")
    await _conversation(session)
    await partitioning.ensure(session, _chat_group(), [])  # the chat list partitions
    async with db_engine.connect() as other:
        blocker = await other.begin()
        # Another transaction is creating June's revisions table: June's step waits for it and gives up.
        await other.execute(text("CREATE TABLE conv.passage_revisions_chat_2031_06 (id uuid)"))
        try:
            created = await ensure_conversation_partitions(session, today=TODAY)
        finally:
            await blocker.rollback()

    assert not any("_2031_06" in name for name in created["chat"])
    assert "conv.passages_chat_2031_05" in created["chat"]
    assert "conv.passages_chat_2031_07" in created["chat"]
    assert not await _exists(session, "conv.passages_chat_2031_06")  # the month's siblings go together

    assert any("_2031_06" in name for name in (await ensure_conversation_partitions(session, today=TODAY))["chat"])


@pytest.fixture
def periodic_run(session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
    """Run the periodic job on the test connection so all its DDL rolls back."""

    @asynccontextmanager
    async def task_session():
        yield session

    monkeypatch.setattr(_async, "task_session", task_session)
    monkeypatch.setattr(partitioning, "_current_month", lambda: TODAY.replace(day=1))
    return cleanup._drop_partition_exclusions_async


async def test_the_periodic_run_retries_the_first_partitions_of_a_kind_in_use(
    session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    periodic_run,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(partitions_module, "LOCK_TIMEOUT", "150ms")
    chat = await _conversation(session)
    assert not await _exists(session, "conv.passages_chat")
    async with db_engine.connect() as blocker, blocker.begin():
        await blocker.execute(text("LOCK TABLE ONLY conv.passages IN SHARE UPDATE EXCLUSIVE MODE"))
        assert await partitioning.ensure(session, _chat_group(), [TODAY.replace(day=1)]) == []
    assert "55P03" in caplog.text
    assert not await _exists(session, "conv.passages_chat")
    assert await conversation_partitions.status(session, today=TODAY) == "missing"

    await periodic_run()

    for table in TABLES:
        assert await _exists(session, f"conv.{table}_chat_default")
        assert await _exists(session, f"conv.{table}_chat_2031_05")
        assert await _exists(session, f"conv.{table}_chat_2031_06")
    passage = await _passage(session, chat, datetime(2031, 5, 15, 11, tzinfo=UTC))
    assert await _home(session, "passages", "id", passage) == "conv.passages_chat_2031_05"
    assert await _children(session, "email") == sorted(f"conv.{table}_email_default" for table in TABLES)
    await conversation_partitions.record_blocked(session)
    assert await conversation_partitions.status(session, today=TODAY) == "ok"


async def test_an_enabled_module_nobody_uses_needs_no_months(session: AsyncSession, periodic_run) -> None:
    session.add(ProjectFactory.build(modules=("conversations",)))
    await session.flush()
    await conversation_partitions.record_blocked(session)
    assert await conversation_partitions.status(session, today=TODAY) == "ok"

    await periodic_run()

    # Only what the first message needs to be stored.
    assert await _children(session, "chat") == sorted(f"conv.{table}_chat_default" for table in TABLES)


async def test_the_periodic_run_makes_the_next_month_of_the_batches(session: AsyncSession, periodic_run) -> None:
    session.add(Source(kind="telegram", name="Harbour bot"))
    await session.flush()
    assert await conversation_partitions.status(session, today=TODAY) == "missing"

    await periodic_run()

    assert await _exists(session, "conv.ingest_batches_2031_06")
    await conversation_partitions.record_blocked(session)
    assert await conversation_partitions.status(session, today=TODAY) == "ok"


async def test_two_concurrent_runs_create_each_partition_once(db_engine: AsyncEngine) -> None:
    group = _chat_group()
    months = [date(2031, 5, 1), date(2031, 6, 1)]

    async def run() -> list[str]:
        async with db_engine.connect() as conn:
            transaction = await conn.begin()
            session = AsyncSession(bind=conn)
            try:
                created = await partitioning.ensure(session, group, months)
                await asyncio.sleep(0.3)  # hold the lock while the other run tries
                return created
            finally:
                await transaction.rollback()

    first, second = await asyncio.gather(run(), run())

    assert sorted([first, second], key=len)[0] == []  # the second run found the lock held and did nothing
    winner = max(first, second, key=len)
    assert [name for name in winner if re.search(r"_\d{4}_\d{2}$", name)] == [
        f"conv.{table}_chat_{month:%Y_%m}" for month in months for table in TABLES
    ]


# ---------------------------------------------------------------------------
# Default partition split
# ---------------------------------------------------------------------------


async def test_rows_in_the_default_partition_move_into_their_month_and_still_read(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)
    passage = await _passage(session, chat, OLD)
    history = await _history(session, chat, OLD)
    assert await _home(session, "passages", "id", passage) == "conv.passages_chat_default"
    assert set((await _homes(session, history)).values()) == {
        "conv.passage_revisions_chat_default",
        "conv.passage_redactions_chat_default",
        "conv.passage_revision_originals_chat_default",
    }

    created = await ensure_conversation_partitions(session, today=TODAY)

    assert created["chat"] == [f"conv.{table}_chat_2026_05" for table in TABLES]
    assert await _home(session, "passages", "id", passage) == "conv.passages_chat_2026_05"
    assert await _homes(session, history) == {
        "revision": "conv.passage_revisions_chat_2026_05",
        "redaction": "conv.passage_redactions_chat_2026_05",
        "original": "conv.passage_revision_originals_chat_2026_05",
    }
    # Read by id and by conversation, through the facade.
    assert list(await conversations.passages_by_ids(session, [passage])) == [passage]
    by_conversation = await session.scalars(
        text("SELECT id FROM conv.passages WHERE conversation_id = :c"), {"c": chat}
    )
    assert by_conversation.all() == [passage]
    # Nothing was lost to a cascade on the way.
    assert (
        await session.scalar(
            text("SELECT text FROM conv.passage_redactions WHERE id = :id"), {"id": history["redaction"]}
        )
        == "secret"
    )


async def test_attachments_and_reactions_move_with_their_message(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)
    passage = await _passage(session, chat, OLD)
    await _extras(session, chat, passage)
    assert await _home(session, "passage_attachments", "passage_id", passage) == "conv.passage_attachments_chat_default"

    await ensure_conversation_partitions(session, today=TODAY)

    for table in ("passage_attachments", "passage_reactions"):
        assert await _home(session, table, "passage_id", passage) == f"conv.{table}_chat_2026_05"
    # Nothing was lost to the cascade on the way, and it still works: the message takes them with it.
    await session.execute(text("DELETE FROM conv.passages WHERE id = :p"), {"p": passage})
    for table in ("passage_attachments", "passage_reactions"):
        assert await _home(session, table, "passage_id", passage) is None


async def test_a_row_outside_the_month_pointing_into_it_keeps_the_month_in_the_default(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)
    revision = uuid7_at(OLD)
    await session.execute(
        text(
            "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action)"
            " VALUES ('chat', :id, :c, 1, 'redact')"
        ),
        {"id": revision, "c": chat},
    )
    # A redaction of May 2031 pointing at a revision of May 2026: moving the revision would cascade into it.
    redaction = uuid7_at(datetime(2031, 5, 20, tzinfo=UTC))
    await session.execute(
        text(
            'INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start, "end",'
            " text)"
            " VALUES ('chat', :id, :c, 1, :rev, 0, 4, 'kept')"
        ),
        {"id": redaction, "c": chat, "rev": revision},
    )

    created = await ensure_conversation_partitions(session, today=TODAY)

    assert created == {}
    assert await _home(session, "passage_revisions", "id", revision) == "conv.passage_revisions_chat_default"
    assert await _home(session, "passage_redactions", "id", redaction) == "conv.passage_redactions_chat_2031_05"


# ---------------------------------------------------------------------------
# Drop a month
# ---------------------------------------------------------------------------


async def test_drop_month_refuses_the_current_and_a_future_month(session: AsyncSession) -> None:
    for month in (date(2031, 5, 1), date(2031, 5, 31), date(2031, 6, 1)):
        with pytest.raises(ValueError, match="not wholly in the past"):
            await conversations.drop_partition_month(session, "chat", month, today=TODAY)
    with pytest.raises(ValueError, match="unknown conversation kind"):
        await conversations.drop_partition_month(session, "fax", date(2020, 1, 1), today=TODAY)


async def test_drop_month_drops_every_sibling_of_that_month_and_kind_only(session: AsyncSession) -> None:
    chat = await _conversation(session)
    meeting = await _conversation(session, "meeting")
    await ensure_conversation_partitions(session, today=TODAY)
    old = await _passage(session, chat, OLD)
    await _extras(session, chat, old)
    old_history = await _history(session, chat, OLD)
    next_month = datetime(2026, 6, 2, tzinfo=UTC)
    kept = await _passage(session, chat, next_month)
    kept_history = await _history(session, chat, next_month)
    other_kind = await _passage(session, meeting, OLD, kind="meeting")
    await ensure_conversation_partitions(session, today=TODAY)  # May and June 2026 out of the default
    assert await _home(session, "passages", "id", old) == "conv.passages_chat_2026_05"

    dropped = await conversations.drop_partition_month(session, "chat", date(2026, 5, 1), today=TODAY)

    assert sorted(dropped) == sorted(f"conv.{table}_chat_2026_05" for table in TABLES)
    for name in dropped:
        assert not await _exists(session, name)
    assert await _home(session, "passages", "id", old) is None
    assert set((await _homes(session, old_history)).values()) == {None}
    assert await _home(session, "passages", "id", kept) == "conv.passages_chat_2026_06"
    assert None not in (await _homes(session, kept_history)).values()
    assert await _home(session, "passages", "id", other_kind) is not None  # meeting of the same month stays


async def test_drop_month_deletes_rows_of_a_month_that_never_got_its_partition(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await partitioning.ensure(session, _chat_group(), [])  # list partitions only
    old = await _passage(session, chat, OLD)
    await _extras(session, chat, old)
    kept = await _passage(session, chat, datetime(2026, 6, 2, tzinfo=UTC))

    assert await conversations.drop_partition_month(session, "chat", date(2026, 5, 1), today=TODAY) == []

    assert await _home(session, "passages", "id", old) is None
    for table in ("passage_attachments", "passage_reactions"):
        assert await _home(session, table, "passage_id", old) is None
    assert await _home(session, "passages", "id", kept) == "conv.passages_chat_default"


async def test_drop_month_waits_for_no_one_while_another_run_holds_the_lock(db_engine: AsyncEngine) -> None:
    group = _chat_group()
    async with db_engine.connect() as holder, db_engine.connect() as dropper:
        held = await holder.begin()
        await partitioning.ensure(AsyncSession(bind=holder), group, [])
        tried = await dropper.begin()
        try:
            with pytest.raises(PartitionsBusyError):
                await conversations.drop_partition_month(
                    AsyncSession(bind=dropper), "chat", date(2026, 5, 1), today=TODAY
                )
        finally:
            await tried.rollback()
            await held.rollback()


# ---------------------------------------------------------------------------
# Health, audit, registry, audit log
# ---------------------------------------------------------------------------


async def test_status_is_missing_until_the_task_creates_next_month(session: AsyncSession) -> None:
    await _conversation(session)
    assert await conversation_partitions.status(session, today=TODAY) == "missing"

    await ensure_conversation_partitions(session, today=TODAY)
    await conversation_partitions.record_blocked(session)
    assert await conversation_partitions.status(session, today=TODAY) == "ok"

    await session.execute(
        text("ALTER TABLE conv.passage_redactions_chat DETACH PARTITION conv.passage_redactions_chat_2031_06")
    )
    await session.execute(text("DROP TABLE conv.passage_redactions_chat_2031_06"))
    assert await conversations.missing_partitions_next_month(session, today=TODAY) == [
        "conv.passage_redactions_chat_2031_06"
    ]
    assert await conversation_partitions.status(session, today=TODAY) == "missing"

    await ensure_conversation_partitions(session, today=TODAY)
    assert await conversation_partitions.status(session, today=TODAY) == "ok"


async def test_the_run_is_audited_once_per_kind_as_autonomous(session: AsyncSession) -> None:
    await _conversation(session)
    created = await conversation_partitions.ensure_and_audit(session, today=TODAY, commit=True)
    await session.flush()

    rows = (
        await session.scalars(
            only_own_audit_rows(
                select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_partitions_created")
            )
        )
    ).all()
    assert {row.details["kind"]: row.details["created"] for row in rows} == created
    assert any(name.endswith("_chat_2031_05") for name in created["chat"])
    assert {(row.details["autonomous"], row.user_id) for row in rows} == {(True, None)}

    assert await conversation_partitions.ensure_and_audit(session, today=TODAY) == {}


async def _partitioned_tables(session: AsyncSession) -> set[str]:
    """The qualified name of every partitioned table in the database."""
    return set(
        (
            await session.scalars(
                text(
                    "SELECT n.nspname || '.' || c.relname FROM pg_partitioned_table p"
                    " JOIN pg_class c ON c.oid = p.partrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
                )
            )
        ).all()
    )


async def test_the_registry_covers_every_partitioned_table(session: AsyncSession) -> None:
    await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)  # adds the chat list partitions
    found = await _partitioned_tables(session)

    # Both ways: no partitioned table without an owner, and no owner naming a table that is not partitioned.
    assert found - known_partitioned_tables() == set(), (
        "register it in registry() or partitioned_tables_owned_elsewhere()"
    )
    assert known_partitioned_tables() - found == set()
    assert "conv.passages_chat" in found
    assert {"public.chunk_embeddings", "public.entity_vectors"} <= found  # owned by the vector store


async def test_a_partitioned_table_without_an_owner_is_reported(session: AsyncSession) -> None:
    await session.execute(text("CREATE TABLE public.unowned_partitioned (id int) PARTITION BY LIST (id)"))
    found = await _partitioned_tables(session)

    assert found - known_partitioned_tables() == {"public.unowned_partitioned"}


async def test_the_audit_log_is_unchanged_by_a_conversation_run(session: AsyncSession) -> None:
    await _conversation(session)
    audit = await ensure_partitions(session, months_ahead=1, today=TODAY)

    assert audit == ["security_audit_logs_2031_05", "security_audit_logs_2031_06"]
    conversation_run = await ensure_conversation_partitions(session, today=TODAY)
    assert not any("security_audit_logs" in name for names in conversation_run.values() for name in names)
    assert await ensure_partitions(session, months_ahead=1, today=TODAY) == []


# ---------------------------------------------------------------------------
# Review findings: time zone, cross-month keys, the key list
# ---------------------------------------------------------------------------


async def test_waiting_months_are_found_in_utc_whatever_the_session_time_zone(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL TimeZone = 'America/New_York'"))
    chat = await _conversation(session)
    await conversations.ensure_partitions(session, today=TODAY)
    first_instant = await _passage(session, chat, datetime(2026, 5, 1, 0, 0, tzinfo=UTC))  # still April in New York

    created = await ensure_conversation_partitions(session, today=TODAY)

    assert created["chat"] == [f"conv.{table}_chat_2026_05" for table in TABLES]
    assert await _home(session, "passages", "id", first_instant) == "conv.passages_chat_2026_05"


async def test_non_v7_ids_do_not_create_a_waiting_month(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await conversations.ensure_partitions(session, today=TODAY)
    passage_id = uuid.UUID("0196c18c-6e00-4000-8000-000000000001")
    await _passage(session, chat, OLD, passage_id=passage_id)

    assert await ensure_conversation_partitions(session, today=TODAY) == {}
    assert await _home(session, "passages", "id", passage_id) == "conv.passages_chat_default"


async def _cross_month_redaction(session: AsyncSession, chat: int) -> tuple[uuid.UUID, uuid.UUID]:
    """A revision of May 2026 and a redaction of June 2026 pointing at it."""
    revision, redaction = uuid7_at(OLD), uuid7_at(datetime(2026, 6, 20, tzinfo=UTC))
    await session.execute(
        text(
            "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action)"
            " VALUES ('chat', :id, :c, 1, 'redact')"
        ),
        {"id": revision, "c": chat},
    )
    await session.execute(
        text(
            'INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start, "end",'
            " text) VALUES ('chat', :id, :c, 1, :rev, 0, 4, 'kept')"
        ),
        {"id": redaction, "c": chat, "rev": revision},
    )
    return revision, redaction


async def test_drop_month_refuses_a_month_another_month_points_into_and_keeps_every_sibling(
    session: AsyncSession,
) -> None:
    chat = await _conversation(session)
    await conversations.ensure_partitions(session, months_ahead=0, today=date(2026, 5, 3))  # May 2026 created
    passage = await _passage(session, chat, OLD)
    revision, redaction = await _cross_month_redaction(session, chat)

    with pytest.raises(PartitionBlockedError):
        await conversations.drop_partition_month(session, "chat", date(2026, 5, 1), today=TODAY)

    for table in TABLES:
        assert await _exists(session, f"conv.{table}_chat_2026_05")
    assert await _home(session, "passages", "id", passage) == "conv.passages_chat_2026_05"
    assert await _home(session, "passage_revisions", "id", revision) == "conv.passage_revisions_chat_2026_05"
    assert await _home(session, "passage_redactions", "id", redaction) == "conv.passage_redactions_chat_default"


async def test_drop_month_refuses_rows_in_the_default_that_another_month_points_into(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await partitioning.ensure(session, _chat_group(), [])  # list partitions only: May sits in the default
    revision, redaction = await _cross_month_redaction(session, chat)

    with pytest.raises(PartitionBlockedError):
        await conversations.drop_partition_month(session, "chat", date(2026, 5, 1), today=TODAY)

    assert await _home(session, "passage_revisions", "id", revision) == "conv.passage_revisions_chat_default"
    assert await _home(session, "passage_redactions", "id", redaction) == "conv.passage_redactions_chat_default"


async def test_a_month_pointed_into_from_another_is_reported_blocked(session: AsyncSession) -> None:
    redis = await get_redis()
    chat = await _conversation(session)
    await conversations.ensure_partitions(session, today=TODAY)  # next month there: not "missing"
    await redis.delete(conversation_partitions.BLOCKED_CACHE_KEY)
    assert await conversation_partitions.status(session, today=TODAY) == "unknown"  # no reading yet
    assert await conversation_partitions.record_blocked(session) == {}
    assert await conversation_partitions.status(session, today=TODAY) == "ok"

    await _cross_month_redaction(session, chat)

    # June's redaction points at May's revision: May is the month that cannot leave the default nor be dropped.
    assert await conversation_partitions.status(session, today=TODAY) == "ok"  # health reads the last reading
    blocked = await conversation_partitions.record_blocked(session)
    assert blocked == {"chat": [date(2026, 5, 1)]}
    assert await conversation_partitions.status(session, today=TODAY) == "blocked"
    # A reading older than two days is not trusted; one that cannot be read is unknown too.
    stale = {"at": time.time() - conversation_partitions.BLOCKED_STALE_SECONDS - 60, "months": {}}
    await redis.set(conversation_partitions.BLOCKED_CACHE_KEY, json.dumps(stale))
    assert await conversation_partitions.status(session, today=TODAY) == "unknown"
    await redis.set(conversation_partitions.BLOCKED_CACHE_KEY, "not json")
    assert await conversation_partitions.status(session, today=TODAY) == "unknown"
    await redis.delete(conversation_partitions.BLOCKED_CACHE_KEY)
    chat_entry = next(k for k in await conversations.partition_overview(session, today=TODAY) if k.kind == "chat")
    assert chat_entry.blocked_months == blocked["chat"]


async def test_a_month_whose_history_stays_inside_it_drops_whole(session: AsyncSession) -> None:
    """What a redaction writes now: its rows and the rows it hid in one month; the drop takes them all."""
    chat = await _conversation(session)
    await conversations.ensure_partitions(session, months_ahead=0, today=date(2026, 5, 3))  # May 2026 created
    passage = await _passage(session, chat, OLD)
    history = await _history(session, chat, OLD)
    june = await _passage(session, chat, datetime(2026, 6, 2, tzinfo=UTC))
    assert await conversations.blocked_partition_months(session) == {}

    dropped = await conversations.drop_partition_month(session, "chat", date(2026, 5, 1), today=TODAY)

    assert sorted(dropped) == sorted(f"conv.{table}_chat_2026_05" for table in TABLES)
    assert await _home(session, "passages", "id", passage) is None
    assert set((await _homes(session, history)).values()) == {None}
    assert await _home(session, "passages", "id", june) == "conv.passages_chat_default"


async def test_drop_month_leaves_the_callers_lock_timeout_as_it_was(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL lock_timeout = '42s'"))
    await partitioning.ensure(session, _chat_group(), [])

    await conversations.drop_partition_month(session, "chat", date(2026, 5, 1), today=TODAY)

    assert await session.scalar(text("SELECT current_setting('lock_timeout')")) == "42s"


async def test_the_key_list_of_the_group_matches_the_catalog(session: AsyncSession) -> None:
    """A foreign key between the passage tables missing from REFERENCES would turn a split into a cascade."""
    rows = await session.execute(
        text(
            "SELECT child.relname, parent.relname,"
            " ARRAY(SELECT attname FROM unnest(c.conkey) WITH ORDINALITY k(n, i)"
            "       JOIN pg_attribute ON attrelid = c.conrelid AND attnum = k.n ORDER BY k.i),"
            " ARRAY(SELECT attname FROM unnest(c.confkey) WITH ORDINALITY k(n, i)"
            "       JOIN pg_attribute ON attrelid = c.confrelid AND attnum = k.n ORDER BY k.i)"
            " FROM pg_constraint c JOIN pg_class child ON child.oid = c.conrelid"
            " JOIN pg_class parent ON parent.oid = c.confrelid"
            " WHERE c.contype = 'f' AND c.conparentid = 0"
            " AND child.relname = ANY(:tables) AND parent.relname = ANY(:tables)"
        ),
        {"tables": list(TABLES)},
    )
    in_catalog = {(child, parent, tuple(ccols), tuple(pcols)) for child, parent, ccols, pcols in rows.all()}
    declared = {
        (TABLES[ref.child], TABLES[ref.parent], ref.child_columns, ref.parent_columns)
        for ref in partitions_module.REFERENCES
    }
    assert in_catalog == declared
    assert [table for table, _key in partitions_module.SIBLINGS] == list(TABLES)
