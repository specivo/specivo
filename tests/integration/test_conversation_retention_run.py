"""The daily retention run against PostgreSQL: what goes, what stays, and what the preview said before.

Serial: it drops partitions. Everything is rolled back (as in
``test_conversation_partitions.py``, whose rows it uses). Dates are explicit,
in 2028 to 2031, so no real partition is in the way.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.request import Request
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.conversations.models.search import PassageChunk
from specivo.conversations.services import partitions, retention_run
from specivo.core.config import get_settings
from specivo.core.partitioning import PartitionsBusyError
from specivo.models.search import EmbeddingModel
from specivo.models.security_audit import SecurityAuditLog
from specivo.schemas.conversation_retention import RetentionPreview
from specivo.services import conversation_retention
from tests.integration.conversation_search_world import embed_all
from tests.integration.test_conversation_partitions import TABLES, _conversation, _extras, _history, _passage

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

NOW = datetime(2031, 5, 10, 3, 20, tzinfo=UTC)
#: 25 months before: the newest month past 24 whole months, and the oldest one kept.
EXPIRED = datetime(2029, 4, 14, 9, 30, tzinfo=UTC)
KEPT = datetime(2029, 5, 1, 0, 0, 1, tzinfo=UTC)
RECENT = datetime(2031, 5, 9, 12, tzinfo=UTC)


@pytest_asyncio.fixture
async def session(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncSession]:
    monkeypatch.setattr(retention_run, "RETRY_AFTER", ())
    settings = get_settings()
    monkeypatch.setattr(settings, "conversation_retention_chat_months", 24)
    monkeypatch.setattr(settings, "conversation_retention_email_months", 36)
    monkeypatch.setattr(settings, "conversation_retention_meeting_months", 0)
    async with db_engine.connect() as conn:
        transaction = await conn.begin()
        # A commit of the run ends a savepoint; its rollback undoes only the step.
        db = AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint")
        try:
            for kind in ("chat", "meeting"):  # only a kind in use gets months
                await _conversation(db, kind)
            for month in (EXPIRED.date(), KEPT.date(), RECENT.date()):
                await conversations.ensure_partitions(db, today=month)
            await db.commit()
            yield db
        finally:
            await db.close()
            await transaction.rollback()


async def _index(db: AsyncSession, chat: int, passage: uuid.UUID, at: datetime, kind: str = "chat") -> None:
    """A chunk of the passage and its vector."""
    chunk = PassageChunk(
        kind=kind,
        id=uuid7_at(at),
        conversation_id=chat,
        project_id=987654,
        passage_ids=[passage],
        first_number=1,
        last_number=1,
        occurred_from=at,
        occurred_to=at,
        content="Hello there",
        search_vector=func.to_tsvector("simple", "Hello there"),
    )
    db.add(chunk)
    await db.flush()
    model = await db.scalar(select(EmbeddingModel.id).limit(1))
    if model is None:
        row = EmbeddingModel(name="retention-test", provider="mock", model_name="retention-test", dimensions=384)
        db.add(row)
        await db.flush()
        model = row.id
    await embed_all(db, [chunk], model)


async def _everything(db: AsyncSession, conversation: int, at: datetime, kind: str = "chat") -> uuid.UUID:
    """A passage with a row in every sibling table."""
    passage = await _passage(db, conversation, at, kind)
    await _history(db, conversation, at, kind)
    if kind == "chat":
        await _extras(db, conversation, passage)
    await _index(db, conversation, passage, at, kind)
    return passage


async def _rows(db: AsyncSession, conversation: int) -> dict[str, int]:
    """The rows of the conversation in each table; the vectors by their chunks' month."""
    counts = {}
    for table in TABLES:
        where = "conversation_id = :c"
        if table == "passage_embeddings":
            where = "chunk_id IN (SELECT id FROM conv.passage_chunks WHERE conversation_id = :c)"
        counts[table] = int(
            await db.scalar(text(f"SELECT count(*) FROM conv.{table} WHERE {where}"), {"c": conversation}) or 0
        )
    return counts


async def _in_month(db: AsyncSession, kind: str, at: datetime) -> int:
    """Every row of every sibling table of that month of the kind, whoever it belongs to."""
    keys = {
        "passage_revision_originals": "revision_id",
        "passage_attachments": "passage_id",
        "passage_reactions": "passage_id",
        "passage_embeddings": "chunk_id",
    }
    lower, upper = partitions.month_bounds(at.date().replace(day=1))
    total = 0
    for table in TABLES:
        key = keys.get(table, "id")
        total += int(
            await db.scalar(
                text(f"SELECT count(*) FROM conv.{table} WHERE kind = :k AND {key} >= :lower AND {key} < :upper"),
                {"k": kind, "lower": lower, "upper": upper},
            )
            or 0
        )
    return total


async def _set(db: AsyncSession, conversation: int, **values: object) -> None:
    row = await db.get_one(Conversation, conversation, populate_existing=True)
    for name, value in values.items():
        setattr(row, name, value)
    await db.commit()


async def _floor(db: AsyncSession, conversation: int) -> datetime | None:
    return await db.scalar(select(Conversation.retention_floor).where(Conversation.id == conversation))


async def _run(db: AsyncSession, at: datetime = NOW) -> tuple[RetentionPreview, conversations.RetentionResult]:
    """The preview before the run, and the run."""
    before = await conversation_retention.preview(db, at - timedelta(minutes=1))
    assert before.next_run_at == at
    return before, await conversation_retention.run_and_audit(db, at)


async def _audited(db: AsyncSession) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "conversation_retention_applied")
        .order_by(SecurityAuditLog.id)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# Whole months
# ---------------------------------------------------------------------------


async def test_a_chat_month_past_24_months_goes_with_everything_and_a_meetings_stays(session: AsyncSession) -> None:
    chat, meeting = await _conversation(session), await _conversation(session, "meeting")
    await _everything(session, chat, EXPIRED)
    await _everything(session, meeting, EXPIRED, "meeting")
    await session.commit()
    meeting_rows = await _rows(session, meeting)
    preview, result = await _run(session)

    assert [(m.kind, m.month, m.action, m.messages) for m in preview.months if m.messages] == [
        ("chat", "2029-04", "drop", 1)
    ]
    assert [m.month for m in result.dropped if m.messages] == [date(2029, 4, 1)]
    assert set((await _rows(session, chat)).values()) == {0}
    assert await _in_month(session, "chat", EXPIRED) == 0
    assert await session.scalar(text("SELECT to_regclass('conv.passage_embeddings_chat_2029_04')")) is None
    assert await _rows(session, meeting) == meeting_rows
    assert meeting_rows["passages"] == 1
    assert await _floor(session, chat) == datetime(2029, 5, 1, tzinfo=UTC)
    assert await _floor(session, meeting) is None


async def test_a_month_without_partitions_goes_from_the_default_ones(session: AsyncSession) -> None:
    chat = await _conversation(session)
    years_ago = datetime(2027, 6, 3, 12, tzinfo=UTC)
    await _everything(session, chat, years_ago)
    await session.commit()
    assert await session.scalar(text("SELECT to_regclass('conv.passages_chat_2027_06')")) is None
    preview, result = await _run(session)
    assert ("2027-06", "drop", 1) in [(m.month, m.action, m.messages) for m in preview.months]
    assert date(2027, 6, 1) in [m.month for m in result.dropped]
    assert set((await _rows(session, chat)).values()) == {0}


async def test_the_oldest_month_kept_stays(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await _everything(session, chat, KEPT)
    await session.commit()
    before = await _rows(session, chat)
    _preview, result = await _run(session)
    assert await _rows(session, chat) == before
    assert not result.messages


async def test_a_month_of_a_held_conversation_keeps_its_rows_only(session: AsyncSession) -> None:
    held, other = await _conversation(session), await _conversation(session)
    await _everything(session, held, EXPIRED)
    await _everything(session, other, EXPIRED)
    await _set(session, held, legal_hold=True)
    before = await _rows(session, held)
    preview, result = await _run(session)

    assert [(m.month, m.action, m.messages) for m in preview.months if m.messages] == [("2029-04", "held", 1)]
    assert preview.message_count == 1
    assert [m.month for m in result.held] == [date(2029, 4, 1)]
    assert result.messages == {other: 1}
    assert await _rows(session, held) == before
    assert set((await _rows(session, other)).values()) == {0}
    # Nothing is left of the month but the held conversation's rows.
    assert await _in_month(session, "chat", EXPIRED) == sum(before.values())
    assert await _floor(session, held) is None

    # The hold is cleared: the next run drops the month.
    await _set(session, held, legal_hold=False)
    _preview, result = await _run(session, NOW + timedelta(days=1))
    assert date(2029, 4, 1) in [m.month for m in result.dropped]
    assert set((await _rows(session, held)).values()) == {0}


async def test_a_hold_set_after_the_plan_was_made_counts(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _conversation(session)
    await _everything(session, chat, EXPIRED)
    await session.commit()
    before = await _rows(session, chat)
    floors = retention_run._Run.move_floors

    async def _then_held(run: retention_run._Run) -> None:
        await floors(run)
        await _set(session, chat, legal_hold=True)

    monkeypatch.setattr(retention_run._Run, "move_floors", _then_held)
    result = await conversation_retention.run_and_audit(session, NOW)
    assert await _rows(session, chat) == before
    assert date(2029, 4, 1) in [m.month for m in result.held]
    assert date(2029, 4, 1) not in [m.month for m in result.dropped]


async def test_a_month_another_one_points_into_is_reported_and_left(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await _passage(session, chat, EXPIRED)
    ids = await _history(session, chat, EXPIRED)
    await session.execute(
        text(
            'INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start, "end",'
            " text) VALUES ('chat', :id, :c, 1, :rev, 0, 6, 'secret')"
        ),
        {"id": uuid7_at(KEPT), "c": chat, "rev": ids["redact"]},
    )
    await session.commit()
    before = await _rows(session, chat)
    preview, result = await _run(session)
    assert [(m.month, m.action, m.messages) for m in preview.months if m.action == "blocked"] == [
        ("2029-04", "blocked", 0)
    ]
    assert [m.month for m in result.blocked] == [date(2029, 4, 1)]
    assert await _rows(session, chat) == before


# ---------------------------------------------------------------------------
# Fewer days
# ---------------------------------------------------------------------------


async def test_a_chat_kept_for_30_days_loses_what_is_older_and_others_do_not(session: AsyncSession) -> None:
    short, other = await _conversation(session), await _conversation(session)
    edge = datetime(2031, 4, 10, tzinfo=UTC)  # 30 days before the day of the run
    indexed = {}
    for chat in (short, other):
        for at in (KEPT, edge - timedelta(milliseconds=1), edge):
            passage = await _passage(session, chat, at)
            await _history(session, chat, at)
            if at == KEPT:
                indexed[chat] = passage
                await _index(session, chat, passage, at)
    await _set(session, short, conversation_retention_days=30)
    untouched = await _rows(session, other)
    preview, result = await _run(session)

    [listed] = preview.conversations
    assert (listed.messages, preview.message_count, preview.conversation_count) == (2, 2, 1)
    assert result.messages == {short: 2}
    assert await _rows(session, other) == untouched
    left = await _rows(session, short)
    assert (left["passages"], left["passage_revisions"], left["passage_redactions"]) == (1, 2, 1)
    assert (left["passage_revision_originals"], left["passage_embeddings"]) == (1, 0)
    pointing = select(func.count()).select_from(PassageChunk).where(PassageChunk.passage_ids.contains([indexed[short]]))
    assert await session.scalar(pointing) == 0
    assert await _floor(session, short) == edge


async def test_batches_go_on_after_a_run_that_stopped(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retention_run, "BATCH", 2)
    chat = await _conversation(session)
    for minute in range(5):
        await _passage(session, chat, KEPT + timedelta(minutes=minute))
    await _set(session, chat, conversation_retention_days=30)
    batches: list[int] = []
    one_batch = retention_run._Run._batch

    async def _counted(*args: object) -> int:
        batches.append(await one_batch(*args))  # type: ignore[arg-type]
        return batches[-1]

    monkeypatch.setattr(retention_run._Run, "_batch", _counted)
    monkeypatch.setattr(conversation_retention, "soft_limit_reached", lambda: bool(batches))
    first = await conversation_retention.run_and_audit(session, NOW)
    assert (first.messages, first.stopped) == ({chat: 2}, True)
    assert (await _rows(session, chat))["passages"] == 3
    [row] = await _audited(session)
    assert (row.details["messages_deleted"], row.details["stopped_early"]) == (2, True)

    monkeypatch.setattr(conversation_retention, "soft_limit_reached", lambda: False)
    second = await conversation_retention.run_and_audit(session, NOW)
    assert (second.messages, second.stopped) == ({chat: 3}, False)
    assert (await _rows(session, chat))["passages"] == 0

    # Nothing left: nothing done, and no audit row.
    third = await conversation_retention.run_and_audit(session, NOW)
    assert not third.did_anything
    assert len(await _audited(session)) == 2


# ---------------------------------------------------------------------------
# What is left, failures, the audit row
# ---------------------------------------------------------------------------


async def _request(db: AsyncSession, chat: int, last_at: datetime) -> None:
    db.add(
        Request(
            conversation_id=chat,
            project_id=987654,
            first_number=1,
            last_number=1,
            opened_at=last_at,
            last_at=last_at,
            waiting_since=last_at,
            due_at=last_at,
        )
    )
    await db.flush()


async def test_requests_and_message_keys_go_with_their_messages(session: AsyncSession) -> None:
    chat = await _conversation(session)
    old, new = await _passage(session, chat, EXPIRED), await _passage(session, chat, RECENT)
    for name, passage in (("1", old), ("2", new), ("3", None)):
        await session.execute(
            text("INSERT INTO conv.message_keys (conversation_id, external_id, passage_id) VALUES (:c, :e, :p)"),
            {"c": chat, "e": name, "p": passage},
        )
    await _request(session, chat, EXPIRED)
    await _request(session, chat, RECENT)
    await session.commit()
    preview, result = await _run(session)
    assert (preview.request_count, result.requests, result.message_keys) == (1, 1, 1)
    keys = await session.scalars(
        text("SELECT external_id FROM conv.message_keys WHERE conversation_id = :c ORDER BY 1"), {"c": chat}
    )
    assert keys.all() == ["2", "3"]
    left = await session.scalars(select(Request.last_at).where(Request.conversation_id == chat))
    assert left.all() == [RECENT]


async def test_suggestions_go_with_the_messages_they_name(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await _passage(session, chat, EXPIRED)
    session.add_all(
        RequestSuggestion(
            conversation_id=chat, kind="request", passage_numbers=[n], last_at=at, status="proposed", origin="llm"
        )
        for n, at in ((1, EXPIRED), (2, RECENT))
    )
    await session.commit()
    await _run(session)
    stmt = select(RequestSuggestion.passage_numbers).where(RequestSuggestion.conversation_id == chat)
    assert (await session.scalars(stmt)).all() == [[2]]


async def test_a_month_that_is_busy_is_noted_and_goes_the_next_day(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _conversation(session)
    await _everything(session, chat, EXPIRED)
    await session.commit()
    before = await _rows(session, chat)
    drop = partitions.drop_month

    async def _busy(*_args: object, **_kwargs: object) -> list[str]:
        raise PartitionsBusyError("somebody reads it")

    monkeypatch.setattr(retention_run.partitions, "drop_month", _busy)
    result = await conversation_retention.run_and_audit(session, NOW)
    assert not result.dropped
    assert await _rows(session, chat) == before  # nothing of the step stays behind
    [row] = await _audited(session)
    assert {"target": "chat 2029-04", "error": "PartitionsBusyError"} in row.details["failures"]

    monkeypatch.setattr(retention_run.partitions, "drop_month", drop)
    result = await conversation_retention.run_and_audit(session, NOW + timedelta(days=1))
    assert not result.failures
    assert set((await _rows(session, chat)).values()) == {0}


async def test_a_busy_month_is_tried_again_in_the_same_run(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _conversation(session)
    await _everything(session, chat, EXPIRED)
    await session.commit()
    drop, calls = partitions.drop_month, 0

    async def _busy_once(*args: object, **kwargs: object) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PartitionsBusyError("a backup reads it")
        return await drop(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(retention_run, "RETRY_AFTER", (0,))
    monkeypatch.setattr(retention_run.partitions, "drop_month", _busy_once)
    result = await conversation_retention.run_and_audit(session, NOW)
    assert (calls > 1, result.failures) == (True, [])
    assert set((await _rows(session, chat)).values()) == {0}


async def test_an_unexpected_error_in_one_step_does_not_keep_the_others_from_running(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, short = await _conversation(session), await _conversation(session)
    await _everything(session, old, EXPIRED)
    await _passage(session, short, KEPT)
    await _set(session, short, conversation_retention_days=30)

    async def _broken(*_args: object, **_kwargs: object) -> list[str]:
        raise LookupError("a passage is gone")

    monkeypatch.setattr(retention_run.partitions, "drop_month", _broken)
    result = await conversation_retention.run_and_audit(session, NOW)
    assert {one.error for one in result.failures} == {"LookupError"}
    assert result.messages == {short: 1}


async def test_a_run_that_dies_leaves_an_audit_row(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _dies(*_args: object) -> None:
        raise ValueError("no plan")

    monkeypatch.setattr(retention_run.retention, "make_plan", _dies)
    with pytest.raises(ValueError, match="no plan"):
        await conversation_retention.run_and_audit(session, NOW)
    [row] = await _audited(session)
    assert row.details["stopped_early"] is True
    assert row.details["failures"] == [{"target": "run", "error": "ValueError"}]


async def test_mail_past_36_months_goes_too(session: AsyncSession) -> None:
    mail = await _conversation(session, "email")
    old, kept = await _passage(session, mail, datetime(2028, 4, 30, 23, 59, tzinfo=UTC), "email"), None
    kept = await _passage(session, mail, EXPIRED, "email")
    await session.commit()
    await _run(session)
    left = await session.scalars(text("SELECT id FROM conv.passages WHERE conversation_id = :c"), {"c": mail})
    assert left.all() == [kept] and old != kept


async def test_the_audit_row_has_counts_and_nobody_behind_it(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await _everything(session, chat, EXPIRED)
    await session.commit()
    _preview, result = await _run(session)
    [row] = await _audited(session)
    assert (row.user_id, row.details["autonomous"]) == (None, True)
    assert {"kind": "chat", "month": "2029-04", "messages": 1} in row.details["months_dropped"]
    assert row.details["partitions_dropped"] == result.partitions >= len(TABLES)
    assert "Hello" not in str(row.details) and "secret" not in str(row.details)


async def test_a_floor_never_moves_back(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = await _conversation(session)
    await _set(session, chat, conversation_retention_days=30)
    await _run(session)
    floor = await _floor(session, chat)
    await _set(session, chat, conversation_retention_days=None)
    monkeypatch.setattr(get_settings(), "conversation_retention_chat_months", 0)
    await _run(session, NOW + timedelta(days=1))
    assert await _floor(session, chat) == floor == datetime(2031, 4, 10, tzinfo=UTC)
