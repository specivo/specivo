"""Inbound mail core against the database: intake, dedupe, the pipeline, retries, the sweeper and the purge.

Runs ``accept()`` and ``process()`` on the test's own session; the hand-off to
Celery is the autouse ``_no_inbound_mail_queue`` mock. Raw files go to the
``mail_in_storage`` temporary directory.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import time
from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select, update

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.models.setting import Setting
from specivo.services.inbound_mail import hand_off, intake, storage
from specivo.services.inbound_mail.intake import InactiveSourceError
from specivo.services.inbound_mail.pipeline import (
    MAX_ATTEMPTS,
    STALE_CLAIM_SECONDS,
    STALE_RECEIVED_SECONDS,
    due_message_ids,
)
from specivo.services.inbound_mail.registry import Claim, Notice, Outcome
from specivo.services.inbound_mail.retention import purge_inbound_mail
from specivo.testing.inbound_mail import build_message, enable_mail_in, ingest, registered_handlers, run_pipeline

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

_SUBJECT = "Re: [ACME-1] Quarterly figures for Lumen Bay"
_FROM = "Priya Natarajan <priya.n@example.com>"
_BODY = "The northern warehouse numbers look right to me.\n"


class RecordingHandler:
    """Claims every message, writes a marker setting and answers with *outcome* (or raises *error*)."""

    key = "test_recorder"
    priority = 50

    def __init__(self, outcome: Outcome | None = None, error: Exception | None = None, claims: bool = True) -> None:
        self.outcome = outcome or Outcome(status="processed", trust_level="test_level")
        self.error = error
        self.claims = claims
        self.claimed: list[int] = []
        self.processed: list[tuple[int, dict]] = []

    def claim(self, mail, message):
        self.claimed.append(message.id)
        return Claim({"subject": mail.subject}) if self.claims else None

    async def process(self, session, mail, message, claim):
        self.processed.append((message.id, claim.data))
        session.add(Setting(key=f"test.inbound.{message.id}", value="written by the handler"))
        await session.flush()
        if self.error is not None:
            raise self.error
        return self.outcome


class LowerPriorityHandler(RecordingHandler):
    key = "test_second"
    priority = 60


async def _row(db_session, message_id: int) -> InboundMessage:
    row = await db_session.get(InboundMessage, message_id, populate_existing=True)
    assert row is not None
    return row


async def _marker(db_session, message_id: int) -> str | None:
    return await db_session.scalar(select(Setting.value).where(Setting.key == f"test.inbound.{message_id}"))


async def _source(db_session, *, active: bool = True, name: str = "Support mailbox") -> MailSource:
    source = MailSource(name=name, kind="http", token=os.urandom(8).hex(), is_active=active)
    db_session.add(source)
    await db_session.commit()
    return source


# ---------------------------------------------------------------------------
# Intake
# ---------------------------------------------------------------------------


async def test_accept_stores_the_row_and_the_file_and_queues_processing(
    db_session, mail_in_storage, _no_inbound_mail_queue
):
    source = await _source(db_session)
    raw = build_message(subject=_SUBJECT, from_addr=_FROM, body=_BODY)

    accepted = await ingest(
        db_session, raw, source=source, envelope_from="priya.n@example.com", envelope_to=["tracker@example.com"]
    )

    assert not accepted.duplicate and not accepted.too_large
    row = await _row(db_session, accepted.message_id)
    assert row.status == "received" and row.source_id == source.id
    assert row.from_address == "priya.n@example.com" and row.from_name == "Priya Natarajan"
    assert row.subject == _SUBJECT and row.message_id == "msg-1@mail.example.com"
    assert row.envelope_from == "priya.n@example.com" and row.envelope_to == ["tracker@example.com"]
    assert row.raw_size == len(raw) and row.raw_path == f"{row.raw_sha256}.eml"
    assert (mail_in_storage / row.raw_path).read_bytes() == raw
    _no_inbound_mail_queue.assert_called_once_with(args=[row.id], retry=False)


async def test_the_same_message_again_changes_nothing(db_session, _no_inbound_mail_queue):
    raw = build_message()
    first = await ingest(db_session, raw)
    other_source = await _source(db_session, name="Second mailbox")
    _no_inbound_mail_queue.reset_mock()

    again = await ingest(db_session, raw, source=other_source)

    assert again.duplicate and again.message_id == first.message_id
    assert await db_session.scalar(select(func.count()).select_from(InboundMessage)) == 1
    _no_inbound_mail_queue.assert_not_called()


async def test_a_nul_in_the_message_id_is_stripped_before_it_is_stored(db_session):
    raw = build_message(message_id="<nul-test@example.com>").replace(b"<nul-test@", b"<nul\x00-test@")
    accepted = await ingest(db_session, raw)
    row = await _row(db_session, accepted.message_id)
    assert row.message_id == "nul-test@example.com"
    assert (await ingest(db_session, raw)).duplicate


async def test_raw_8bit_headers_are_stored_and_processed(db_session):
    raw = (
        b"From: J\xe9r\xf4me \xff <jerome@example.com>\r\nTo: tracker@example.com\r\n"
        b"Subject: caf\xe9 \xff report\r\nMessage-ID: <x\xe9y@example.com>\r\n\r\nBody.\r\n"
    )
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, raw)
    row = await _row(db_session, accepted.message_id)
    assert row.subject is not None and row.subject.startswith("caf")
    assert row.message_id is not None and row.message_id.endswith("@example.com")
    assert (await ingest(db_session, raw)).duplicate
    with registered_handlers():
        result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and result.status == "ignored"


async def test_a_message_id_of_control_characters_counts_as_none(db_session):
    raw = build_message(message_id="<only-control@example.com>").replace(b"<only-control@example.com>", b"<\x00\x01>")
    accepted = await ingest(db_session, raw)
    assert (await _row(db_session, accepted.message_id)).message_id is None


async def test_an_earlier_forged_copy_does_not_suppress_the_real_message(
    db_session, mail_in_storage, caplog, _no_inbound_mail_queue
):
    caplog.set_level(logging.INFO, logger="specivo")
    forged = await ingest(db_session, build_message(message_id="<target@example.com>", body="Forged first.\n"))
    _no_inbound_mail_queue.reset_mock()
    real_raw = build_message(message_id="<target@example.com>", body="The real one.\n")

    real = await ingest(db_session, real_raw)

    assert not real.duplicate and real.message_id != forged.message_id
    row = await _row(db_session, real.message_id)
    assert row.message_id == "target@example.com" and row.raw_path is not None
    assert (mail_in_storage / row.raw_path).read_bytes() == real_raw
    _no_inbound_mail_queue.assert_called_once_with(args=[real.message_id], retry=False)
    assert f"already used by message {forged.message_id}" in caplog.text
    # Redelivering either copy is still a duplicate of its own row.
    assert (await ingest(db_session, real_raw)).message_id == real.message_id
    again = await ingest(db_session, build_message(message_id="<target@example.com>", body="Forged first.\n"))
    assert again.duplicate and again.message_id == forged.message_id
    assert await db_session.scalar(select(func.count()).select_from(InboundMessage)) == 2


async def test_a_message_without_message_id_is_deduplicated_by_its_bytes(db_session):
    raw = build_message(message_id=None)
    first = await ingest(db_session, raw)
    assert (await ingest(db_session, raw)).duplicate
    assert not (await ingest(db_session, build_message(message_id=None, body="Another one.\n"))).duplicate
    assert (await _row(db_session, first.message_id)).message_id is None


async def test_an_oversized_message_is_recorded_from_its_headers_only(
    db_session, mail_in_storage, monkeypatch, _no_inbound_mail_queue
):
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    raw = build_message(subject=_SUBJECT, body="x" * (1024 * 1024 + 10))

    accepted = await ingest(db_session, raw)

    assert accepted.too_large
    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.reason, row.raw_path) == ("rejected", "too_large", None)
    assert row.subject == _SUBJECT and row.raw_size == len(raw) and row.processed_at is not None
    assert not mail_in_storage.exists() or not any(mail_in_storage.iterdir())
    _no_inbound_mail_queue.assert_not_called()
    assert (await ingest(db_session, raw)).duplicate


async def test_a_failed_commit_leaves_neither_row_nor_file(db_session, mail_in_storage, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("broker bookkeeping failed")

    monkeypatch.setattr(intake.hand_off, "queue_after_commit", broken)
    with pytest.raises(RuntimeError):
        await intake.accept(db_session, build_message())

    assert await db_session.scalar(select(func.count()).select_from(InboundMessage)) == 0
    assert not any(mail_in_storage.iterdir())


async def test_an_inactive_source_cannot_deliver(db_session):
    source = await _source(db_session, active=False)
    with pytest.raises(InactiveSourceError):
        await intake.accept(db_session, build_message(), source=source)


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


async def test_with_no_handler_a_message_ends_ignored_unmatched(db_session):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    with registered_handlers():
        result = await run_pipeline(db_session, accepted.message_id)

    assert result is not None and (result.status, result.reason) == ("ignored", "unmatched")
    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.reason, row.classification, row.attempts) == ("ignored", "unmatched", "normal", 1)
    assert await run_pipeline(db_session, accepted.message_id) is None


async def test_while_switched_off_nothing_is_processed_or_swept(db_session):
    accepted = await ingest(db_session, build_message())
    handler = RecordingHandler()
    with registered_handlers(handler):
        assert await run_pipeline(db_session, accepted.message_id) is None
        later = utcnow() + timedelta(hours=1)
        assert await due_message_ids(db_session, now=later) == []
        await enable_mail_in(db_session, enabled=False)
        assert await run_pipeline(db_session, accepted.message_id) is None

    assert handler.claimed == []
    assert (await _row(db_session, accepted.message_id)).status == "received"


async def test_a_handler_gets_claim_and_process_and_its_outcome_commits_with_its_writes(db_session):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message(subject=_SUBJECT))
    handler = RecordingHandler(
        Outcome(
            status="processed",
            trust_level="verified_token",
            details={"skipped_attachments": 1},
            notice=Notice(to_user_id=7, template="reply_refused", context={"text": "never stored"}),
        )
    )
    second = LowerPriorityHandler()
    with registered_handlers(second, handler):
        result = await run_pipeline(db_session, accepted.message_id)

    assert result is not None and (result.status, result.handler) == ("processed", "test_recorder")
    assert handler.claimed == [accepted.message_id] and second.claimed == []
    assert handler.processed == [(accepted.message_id, {"subject": _SUBJECT})]
    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.handler, row.trust_level) == ("processed", "test_recorder", "verified_token")
    assert row.details == {"skipped_attachments": 1, "notice": {"to_user_id": 7, "template": "reply_refused"}}
    assert row.processed_at is not None and row.claimed_at is None
    assert await _marker(db_session, accepted.message_id) == "written by the handler"


async def test_the_first_claiming_handler_in_priority_order_owns_the_message(db_session):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    declines = RecordingHandler(claims=False)
    takes = LowerPriorityHandler()
    with registered_handlers(declines, takes):
        result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and result.handler == "test_second"
    assert declines.claimed == [accepted.message_id] and declines.processed == []


async def test_a_rejection_is_final(db_session):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    handler = RecordingHandler(Outcome(status="rejected", reason="token_invalid", trust_level="none"))
    with registered_handlers(handler):
        await run_pipeline(db_session, accepted.message_id)
        assert await run_pipeline(db_session, accepted.message_id, now=utcnow() + timedelta(days=1)) is None

    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.reason, row.next_attempt_at) == ("rejected", "token_invalid", None)
    assert await due_message_ids(db_session, now=utcnow() + timedelta(days=1)) == []
    assert len(handler.processed) == 1


@pytest.mark.parametrize(
    "handler",
    [RecordingHandler(error=RuntimeError("boom with priya.n@example.com")), RecordingHandler(Outcome(status="failed"))],
    ids=["raises", "reports_failed"],
)
async def test_a_failing_handler_rolls_back_its_writes_and_is_retried(db_session, handler):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    with registered_handlers(handler):
        result = await run_pipeline(db_session, accepted.message_id)

        assert result is not None and result.status == "failed"
        row = await _row(db_session, accepted.message_id)
        assert (row.status, row.reason, row.handler, row.attempts) == ("failed", "handler_error", "test_recorder", 1)
        due = row.next_attempt_at
        assert due is not None and due > utcnow()
        assert "priya" not in (row.error or "")
        assert await _marker(db_session, accepted.message_id) is None
        # Not before its time ...
        assert await run_pipeline(db_session, accepted.message_id) is None
        # ... then once it is due, and this time it works.
        handler.error = None
        handler.outcome = Outcome(status="processed")
        result = await run_pipeline(db_session, accepted.message_id, now=due + timedelta(seconds=1))

    assert result is not None and result.status == "processed"
    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.attempts, row.error) == ("processed", 2, None)
    assert await _marker(db_session, accepted.message_id) == "written by the handler"


async def test_retries_stop_after_the_last_attempt(db_session):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    handler = RecordingHandler(error=RuntimeError("still broken"))
    now = utcnow()
    with registered_handlers(handler):
        for _ in range(MAX_ATTEMPTS):
            await run_pipeline(db_session, accepted.message_id, now=now)
            now += timedelta(days=1)
        assert await run_pipeline(db_session, accepted.message_id, now=now) is None

    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.reason, row.attempts, row.next_attempt_at) == ("failed", "max_attempts", MAX_ATTEMPTS, None)
    assert len(handler.processed) == MAX_ATTEMPTS
    assert await due_message_ids(db_session, now=now) == []


async def test_a_claimed_message_is_not_claimed_again_and_a_stale_claim_fences_the_old_attempt(db_session):
    from specivo.services.inbound_mail import pipeline

    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    now = utcnow()
    handler = RecordingHandler()
    with registered_handlers(handler):
        first = await pipeline._claim(db_session, accepted.message_id, now)
        assert first == 1
        # A second worker finds nothing to do while the claim is fresh.
        assert await run_pipeline(db_session, accepted.message_id, now=now + timedelta(seconds=10)) is None
        # The claim went stale (its worker died): a later attempt takes over and finishes.
        later = now + timedelta(seconds=STALE_CLAIM_SECONDS + 1)
        assert accepted.message_id in await due_message_ids(db_session, now=later)
        result = await run_pipeline(db_session, accepted.message_id, now=later)
        assert result is not None and result.status == "processed"
        # The first worker coming back cannot touch the row any more.
        assert await pipeline._run(db_session, accepted.message_id, first) is None

    assert len(handler.processed) == 1
    assert (await _row(db_session, accepted.message_id)).attempts == 2


async def test_a_missing_raw_file_fails_without_retry(db_session, mail_in_storage):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    row = await _row(db_session, accepted.message_id)
    (mail_in_storage / row.raw_path).unlink()
    result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and (result.status, result.reason) == ("failed", "raw_missing")
    assert (await _row(db_session, accepted.message_id)).next_attempt_at is None


async def test_an_unparseable_message_is_rejected(db_session, mail_in_storage):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, b"")
    handler = RecordingHandler()
    with registered_handlers(handler):
        result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and (result.status, result.reason) == ("rejected", "unparseable")
    assert handler.claimed == []


async def test_a_null_sender_stays_apart_from_an_unknown_one(db_session):
    bounce = await ingest(db_session, build_message(message_id="<bounce@example.com>"), envelope_from="<>")
    unknown = await ingest(db_session, build_message(message_id="<unknown@example.com>"))
    assert (await _row(db_session, bounce.message_id)).envelope_from == ""
    assert (await _row(db_session, unknown.message_id)).envelope_from is None


async def test_an_exact_copy_is_a_duplicate_even_after_the_first_key_is_purged(db_session):
    await ingest(db_session, build_message(message_id="<target@example.com>", body="Forged first.\n"))
    real_raw = build_message(message_id="<target@example.com>", body="The real one.\n")
    real = await ingest(db_session, real_raw)
    await db_session.execute(delete(InboundMessage).where(InboundMessage.id != real.message_id))
    await db_session.commit()
    again = await ingest(db_session, real_raw)
    assert again.duplicate and again.message_id == real.message_id


async def test_a_redelivery_restores_a_file_lost_with_an_ambiguous_commit(db_session, mail_in_storage):
    raw = build_message()
    accepted = await ingest(db_session, raw)
    path = mail_in_storage / (await _row(db_session, accepted.message_id)).raw_path
    path.unlink()
    assert (await ingest(db_session, raw)).duplicate
    assert path.read_bytes() == raw


async def test_a_failing_commit_leaves_no_file(db_session, mail_in_storage, monkeypatch):
    async def broken_commit():
        raise ConnectionError("connection lost")

    monkeypatch.setattr(db_session, "commit", broken_commit)
    with pytest.raises(ConnectionError):
        await intake.accept(db_session, build_message())
    monkeypatch.undo()
    assert await db_session.scalar(select(func.count()).select_from(InboundMessage)) == 0
    assert not any(mail_in_storage.iterdir())


async def test_a_raising_claim_does_not_stop_the_other_handlers(db_session):
    class BrokenClaim(RecordingHandler):
        key = "test_broken"
        priority = 10

        def claim(self, mail, message):
            raise RuntimeError("bug in claim")

    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    with registered_handlers(BrokenClaim(), RecordingHandler()):
        result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and (result.status, result.handler) == ("processed", "test_recorder")


async def test_a_handler_that_commits_fails_and_keeps_nothing(db_session):
    class Committer(RecordingHandler):
        async def process(self, session, mail, message, claim):
            session.add(Setting(key=f"test.inbound.{message.id}", value="written by the handler"))
            await session.commit()
            return Outcome(status="processed")

    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    with registered_handlers(Committer()):
        result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and result.status == "failed"
    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.reason) == ("failed", "handler_error")
    assert await _marker(db_session, accepted.message_id) is None


async def test_a_stale_attempt_cannot_record_its_failure_over_a_newer_one(db_session):
    from specivo.services.inbound_mail import pipeline

    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    now = utcnow()
    first = await pipeline._claim(db_session, accepted.message_id, now)
    second = await pipeline._claim(db_session, accepted.message_id, now + timedelta(seconds=STALE_CLAIM_SECONDS + 1))
    assert (first, second) == (1, 2)
    failure = pipeline._HandlerFailedError("test_recorder", "late")
    assert await pipeline._fail(db_session, accepted.message_id, first, "handler_error", failure) is None
    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.attempts, row.error) == ("processing", 2, None)


async def test_a_parse_past_its_deadline_is_recorded_as_unparseable(db_session, monkeypatch):
    from specivo.services.inbound_mail import parse_guard

    monkeypatch.setattr(parse_guard, "CHILD_COMMAND", (sys.executable, "-c", "import time; time.sleep(30)"))
    monkeypatch.setattr(parse_guard, "PARSE_SECONDS", 0.5)
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    handler = RecordingHandler()
    with registered_handlers(handler):
        result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and (result.status, result.reason) == ("rejected", "unparseable")
    row = await _row(db_session, accepted.message_id)
    assert (row.status, row.reason, row.attempts) == ("rejected", "unparseable", 1)
    assert handler.claimed == []


async def test_a_message_over_the_part_limit_is_rejected(db_session):
    from specivo.services.inbound_mail.bounded_parser import PARTS_MAX

    await enable_mail_in(db_session)
    raw = b"From: a@example.com\r\nMessage-ID: <parts@example.com>\r\n"
    raw += b"Content-Type: multipart/mixed; boundary*=''b\r\n\r\n" + b"--b\r\n\r\n" * (PARTS_MAX * 2) + b"--b--\r\n"
    accepted = await ingest(db_session, raw)
    result = await run_pipeline(db_session, accepted.message_id)
    assert result is not None and (result.status, result.reason) == ("rejected", "unparseable")


# ---------------------------------------------------------------------------
# Sweeper
# ---------------------------------------------------------------------------


async def test_the_sweeper_picks_up_a_message_whose_hand_off_was_lost(db_session, _no_inbound_mail_queue):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    now = utcnow()
    assert accepted.message_id not in await due_message_ids(db_session, now=now)
    later = now + timedelta(seconds=STALE_RECEIVED_SECONDS + 1)
    assert await due_message_ids(db_session, now=later) == [accepted.message_id]

    _no_inbound_mail_queue.reset_mock()
    assert hand_off.hand_off([accepted.message_id]) == 1
    _no_inbound_mail_queue.assert_called_once_with(args=[accepted.message_id], retry=False)
    with registered_handlers():
        result = await run_pipeline(db_session, accepted.message_id, now=later)
    assert result is not None and result.status == "ignored"
    assert await due_message_ids(db_session, now=later) == []


async def test_the_sweeper_does_not_queue_a_row_twice_while_it_waits(db_session):
    from specivo.services.inbound_mail.pipeline import take_due_message_ids

    await enable_mail_in(db_session)
    accepted = await ingest(db_session, build_message())
    later = utcnow() + timedelta(seconds=STALE_RECEIVED_SECONDS + 1)
    assert await take_due_message_ids(db_session, now=later) == [accepted.message_id]
    assert await take_due_message_ids(db_session, now=later + timedelta(seconds=30)) == []
    much_later = later + timedelta(seconds=STALE_RECEIVED_SECONDS + 1)
    assert await take_due_message_ids(db_session, now=much_later) == [accepted.message_id]


async def test_a_dead_broker_does_not_fail_the_hand_off(_no_inbound_mail_queue):
    _no_inbound_mail_queue.side_effect = ConnectionError("broker down")
    assert hand_off.hand_off([1, 2]) == 0


# ---------------------------------------------------------------------------
# Purge
# ---------------------------------------------------------------------------


async def _age(db_session, message_id: int, days: int) -> None:
    await db_session.execute(
        update(InboundMessage)
        .where(InboundMessage.id == message_id)
        .values(received_at=utcnow() - timedelta(days=days))
    )
    await db_session.commit()


async def test_the_purge_removes_raw_files_then_rows_and_the_row_outlives_its_file(db_session, mail_in_storage):
    settings = get_settings()
    kept = await ingest(db_session, build_message(message_id="<kept@example.com>"))
    raw_gone = await ingest(db_session, build_message(message_id="<raw-gone@example.com>"))
    row_gone = await ingest(db_session, build_message(message_id="<row-gone@example.com>"))
    await _age(db_session, raw_gone.message_id, settings.mail_in_raw_retention_days + 1)
    await _age(db_session, row_gone.message_id, settings.mail_in_log_retention_days + 1)
    raw_gone_file = mail_in_storage / (await _row(db_session, raw_gone.message_id)).raw_path
    row_gone_file = mail_in_storage / (await _row(db_session, row_gone.message_id)).raw_path

    result = await purge_inbound_mail(db_session)

    assert (result.raw_files, result.rows) == (2, 1)
    assert not raw_gone_file.exists() and not row_gone_file.exists()
    assert (await _row(db_session, raw_gone.message_id)).raw_path is None
    assert await db_session.get(InboundMessage, row_gone.message_id, populate_existing=True) is None
    kept_row = await _row(db_session, kept.message_id)
    assert kept_row.raw_path and (mail_in_storage / kept_row.raw_path).exists()
    # The row stays the dedupe record after its file is gone.
    assert (await ingest(db_session, build_message(message_id="<raw-gone@example.com>"))).duplicate


async def test_a_file_that_cannot_be_removed_keeps_its_row_path(db_session, monkeypatch):
    from specivo.services.inbound_mail import retention

    accepted = await ingest(db_session, build_message())
    await _age(db_session, accepted.message_id, get_settings().mail_in_raw_retention_days + 1)

    def stuck(_name):
        raise PermissionError("read-only volume")

    monkeypatch.setattr(retention.storage, "delete_raw", stuck)
    result = await purge_inbound_mail(db_session)
    assert result.raw_files == 0
    assert (await _row(db_session, accepted.message_id)).raw_path is not None


async def test_the_purge_removes_old_orphan_files_and_stale_partials(db_session, mail_in_storage):
    await ingest(db_session, build_message())
    old = time.time() - (get_settings().mail_in_raw_retention_days + 1) * 86400
    orphan = mail_in_storage / f"{'d' * 64}.eml"
    orphan.write_bytes(b"left by a killed process")
    partial = mail_in_storage / ".abc.part"
    partial.write_bytes(b"half")
    unrelated = mail_in_storage / "notes.txt"
    unrelated.write_bytes(b"not ours")
    for path in (orphan, partial, unrelated):
        os.utime(path, (old, old))

    result = await purge_inbound_mail(db_session)

    assert result.orphan_files == 2
    assert not orphan.exists() and not partial.exists() and unrelated.exists()
    assert len(list(mail_in_storage.glob("*.eml"))) == 1


async def test_reusing_a_leftover_file_keeps_it_from_the_orphan_purge(db_session, mail_in_storage):
    raw = build_message()
    digest = storage.file_name(hashlib.sha256(raw).hexdigest())
    mail_in_storage.mkdir(parents=True)
    leftover = mail_in_storage / digest
    leftover.write_bytes(raw)
    old = time.time() - (get_settings().mail_in_raw_retention_days + 1) * 86400
    os.utime(leftover, (old, old))

    await ingest(db_session, raw)
    await purge_inbound_mail(db_session)

    assert leftover.exists()


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


async def test_no_message_text_or_address_is_logged(db_session, caplog):
    caplog.set_level(logging.DEBUG, logger="specivo")
    await enable_mail_in(db_session)
    source = await _source(db_session)
    accepted = await ingest(
        db_session,
        build_message(subject=_SUBJECT, from_addr=_FROM, body=_BODY),
        source=source,
        envelope_from="priya.n@example.com",
        envelope_to=["tracker+secret-token@example.com"],
    )
    await ingest(db_session, build_message(subject=_SUBJECT, from_addr=_FROM, body=_BODY))
    with registered_handlers(RecordingHandler(error=RuntimeError("leaks priya.n@example.com"))):
        await run_pipeline(db_session, accepted.message_id)

    records = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert records
    text = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in records)
    for secret in ("priya", "Lumen Bay", "northern warehouse", "secret-token", "Natarajan"):
        assert secret not in text, secret
