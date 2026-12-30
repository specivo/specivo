"""The partition registry without a database: names, bounds, kinds, refusals, the task and its schedule.

The DDL runs against PostgreSQL in ``tests/integration/test_conversation_partitions.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest

from specivo.conversations import api as conversations
from specivo.conversations.ids import uuid7_at
from specivo.core import partition_retention, partitioning
from specivo.search import vectors
from specivo.services import conversation_partitions
from specivo.tasks import conversations as conversation_tasks
from specivo.tasks.partition_management import (
    AUDIT_LOG,
    known_partitioned_tables,
    partitioned_tables_owned_elsewhere,
    registry,
)

pytestmark = pytest.mark.unit

SIBLINGS = (
    "passages",
    "passage_revisions",
    "passage_redactions",
    "passage_revision_originals",
    "passage_attachments",
    "passage_reactions",
    "passage_chunks",
    "passage_embeddings",
)


def _chat() -> partitioning.SiblingGroup:
    return next(g for g in conversations.partition_groups() if g.key == "conv.chat")


def test_every_kind_has_a_group_of_the_passage_tables_named_by_kind_and_month() -> None:
    assert [g.key for g in conversations.partition_groups()] == ["conv.meeting", "conv.chat", "conv.email"]
    chat = _chat()
    assert [t.parent for t in chat.tables] == [f"conv.{name}_chat" for name in SIBLINGS]
    assert [t.default for t in chat.tables] == [f"conv.{name}_chat_default" for name in SIBLINGS]
    assert [t.name(date(2027, 1, 1)) for t in chat.tables] == [f"conv.{name}_chat_2027_01" for name in SIBLINGS]
    assert [t.key for t in chat.tables] == [
        "id",
        "id",
        "id",
        "revision_id",
        "passage_id",
        "passage_id",
        "id",
        "chunk_id",
    ]
    assert {(t.level.root, t.level.value) for t in chat.tables if t.level} == {
        (f"conv.{name}", "chat") for name in SIBLINGS
    }


def test_month_bounds_meet_from_december_to_january_and_hold_the_month() -> None:
    table = _chat().tables[0]
    december, january = table.bounds(date(2026, 12, 1)), table.bounds(date(2027, 1, 1))
    assert december[1] == january[0]
    lower, upper = (uuid.UUID(b) for b in december)
    for at in (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 31, 23, 59, 59, 999000, tzinfo=UTC)):
        assert lower <= uuid7_at(at) < upper
    assert uuid7_at(datetime(2027, 1, 1, tzinfo=UTC)) >= upper


def test_references_point_at_tables_listed_before_them() -> None:
    for ref in _chat().references:
        assert ref.parent < ref.child


def test_only_references_that_can_leave_their_month_are_counted_before_a_drop() -> None:
    """What shares its parent's key (attachments, reactions, originals) shares its month too."""
    chat = _chat()
    counted = {
        (chat.tables[r.child].parent, chat.tables[r.parent].parent) for r in partition_retention._across_months(chat)
    }
    assert counted == {
        ("conv.passage_redactions_chat", "conv.passage_revisions_chat"),
        ("conv.passage_revision_originals_chat", "conv.passage_redactions_chat"),
    }


def test_an_unknown_kind_is_refused() -> None:
    from specivo.conversations.services.partitions import group  # the package's own test of its module

    with pytest.raises(ValueError, match="unknown conversation kind"):
        group("fax")


def test_the_audit_log_keeps_its_names_and_bounds() -> None:
    (table,) = AUDIT_LOG.tables
    assert (table.parent, table.default, table.key) == (
        "security_audit_logs",
        "security_audit_logs_default",
        "created_at",
    )
    assert table.name(date(2027, 1, 1)) == "security_audit_logs_2027_01"
    # UTC midnight, whatever the session's time zone (older partitions keep the bounds they were made with).
    assert table.bounds(date(2026, 12, 1)) == ("2026-12-01 00:00+00", "2027-01-01 00:00+00")
    assert AUDIT_LOG.month_of_key is None  # only the months asked for, as before
    assert registry()[0] is AUDIT_LOG


def test_the_registry_names_the_fixed_and_the_list_partitioned_tables() -> None:
    names = known_partitioned_tables()
    assert {"public.security_audit_logs", "conv.message_keys", "conv.passages", "conv.passages_email"} <= names
    assert "conv.ingest_batches" in names


def test_the_vector_tables_are_named_with_their_owner() -> None:
    owned = partitioned_tables_owned_elsewhere()

    assert set(owned) == {"specivo.conversations.api", "specivo.search.vectors"}
    assert set(owned[vectors.__name__]) == {"chunk_embeddings", "entity_vectors"}
    assert {"public.chunk_embeddings", "public.entity_vectors"} <= known_partitioned_tables()


@pytest.mark.parametrize("bad", ["conv.passages; DROP TABLE x", "Conv.Passages", "a.b.c", "passages_'x'"])
def test_names_that_are_not_plain_never_reach_sql(bad: str) -> None:
    with pytest.raises(ValueError, match="not plain"):
        partitioning._checked(bad)


@pytest.mark.parametrize("month", [date(2031, 5, 1), date(2031, 5, 31), date(2031, 6, 1), date(2040, 1, 1)])
async def test_drop_month_refuses_before_touching_the_database(month: date) -> None:
    with pytest.raises(ValueError, match="not wholly in the past"):
        await partition_retention.drop_month(None, _chat(), month, today=date(2031, 5, 10))  # type: ignore[arg-type]


def test_beat_runs_the_conversation_partitions_daily_and_the_audit_log_still_has_its_entry() -> None:
    from specivo.tasks import celery_app

    schedule = celery_app.conf.beat_schedule
    assert schedule["ensure-conversation-partitions"] == {
        "task": "specivo.tasks.conversations.ensure_conversation_partitions",
        "schedule": 86400,
    }
    assert schedule["ensure-audit-partitions"]["task"] == "specivo.tasks.cleanup.ensure_audit_partitions"


def test_the_task_runs_autonomously_and_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.services import acting_principal
    from specivo.tasks import _async as async_module

    calls: list[Any] = []

    async def ensure(session: Any, **_: Any) -> dict[str, list[str]]:
        principal = acting_principal.current()
        calls.append(("ensure", principal is not None and principal.autonomous))
        return {"chat": ["conv.passages_chat_2031_05"]}

    class _Session:
        async def commit(self) -> None:
            calls.append(("commit", None))

    class _Factory:
        async def __aenter__(self) -> _Session:
            return _Session()

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(conversation_partitions, "ensure_and_audit", ensure)
    monkeypatch.setattr(async_module, "task_session", lambda: _Factory())

    assert conversation_tasks.run_async(conversation_tasks._ensure_partitions_async()) == {
        "chat": ["conv.passages_chat_2031_05"]
    }
    assert calls == [("ensure", True), ("commit", None)]


def test_partitions_are_checked_when_a_worker_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    from celery.signals import worker_ready

    receivers = [
        ref() if callable(ref) and not hasattr(ref, "__name__") else ref for _key, ref in worker_ready.receivers
    ]
    assert conversation_tasks._ensure_partitions_at_start in receivers

    ran: list[str] = []

    async def fake() -> dict[str, list[str]]:
        ran.append("checked")
        return {}

    monkeypatch.setattr(conversation_tasks, "_ensure_partitions_async", fake)
    conversation_tasks._ensure_partitions_at_start(sender=None)
    assert ran == ["checked"]

    async def broken() -> dict[str, list[str]]:
        raise RuntimeError("database is down")

    monkeypatch.setattr(conversation_tasks, "_ensure_partitions_async", broken)
    conversation_tasks._ensure_partitions_at_start()  # logged, never raised


async def test_the_health_status_is_reused_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    readings = iter(["missing", "ok"])
    now = [1000.0]

    async def status(_session: Any, **_: Any) -> str:
        return next(readings)

    monkeypatch.setattr(conversation_partitions, "status", status)
    monkeypatch.setattr(conversation_partitions, "_clock", lambda: now[0])
    conversation_partitions.forget_status()
    try:
        assert await conversation_partitions.recent_status(None) == "missing"  # type: ignore[arg-type]
        now[0] += conversation_partitions.HEALTH_CACHE_SECONDS - 1
        assert await conversation_partitions.recent_status(None) == "missing"  # type: ignore[arg-type]
        now[0] += 1
        assert await conversation_partitions.recent_status(None) == "ok"  # type: ignore[arg-type]
    finally:
        conversation_partitions.forget_status()


def test_a_months_rows_are_unknown_until_every_sibling_was_analysed() -> None:
    from specivo.conversations.services.partitions import MonthUsage

    usage = MonthUsage(month=date(2031, 5, 1))
    usage.add(10, 8192)
    usage.add(5, 8192)
    assert (usage.rows, usage.bytes, usage.tables) == (15, 16384, 2)
    usage.add(-1, 8192)  # never analysed
    usage.add(7, 8192)
    assert (usage.rows, usage.tables) == (None, 4)


def test_a_drop_locks_the_trees_of_the_tables_joined_by_keys() -> None:
    assert partition_retention._drop_locks(_chat()) == [
        "conv.passages",
        "conv.passage_revisions",
        "conv.passage_redactions",
        "conv.passage_revision_originals",
        "conv.passage_attachments",
        "conv.passage_reactions",
        "conv.passage_chunks",
        "conv.passage_embeddings",
    ]


def test_the_conversation_groups_wait_briefly_and_lock_their_containers_first() -> None:
    chat = _chat()
    assert chat.locks_first == ("conv.conversations", "conv.speakers", "conv.threads")
    assert chat.lock_timeout == "1s"
    assert "AT TIME ZONE 'UTC'" in (chat.month_of_key or "")


async def test_concurrent_health_requests_share_one_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    calls = 0

    async def status(_session: Any, **_: Any) -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return "ok"

    monkeypatch.setattr(conversation_partitions, "status", status)
    conversation_partitions.forget_status()
    try:
        results = await asyncio.gather(*(conversation_partitions.recent_status(None) for _ in range(5)))  # type: ignore[arg-type]
        assert (results, calls) == (["ok"] * 5, 1)
    finally:
        conversation_partitions.forget_status()


async def test_the_clean_up_reports_no_constraint_whose_drop_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    leftover = [("conv.passages_chat_default", "ck_attach_2031_09")]

    async def locked(*_: Any) -> bool:
        return True

    async def found(*_: Any) -> list[tuple[str, str]]:
        return leftover

    async def failed(*_: Any) -> bool:
        return False

    monkeypatch.setattr(partitioning, "_locked", locked)
    monkeypatch.setattr(partitioning, "_leftover_exclusions", found)
    monkeypatch.setattr(partitioning, "_drop_exclusions", failed)
    assert await partitioning.drop_leftover_exclusions(None, _chat()) == []  # type: ignore[arg-type]
