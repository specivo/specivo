"""The IMAP mail source: Specivo polls a mailbox (task ``poll_mail_sources``, the ``poll`` command).

One run of one source (:func:`poll_source`):

1. The source is read, and its password decrypted, into a snapshot; the run
   then holds ``pg_try_advisory_lock(MAIL_IN_SOURCE_POLL, source id)`` on a
   connection of its own, so two workers (or a worker and the ``poll``
   command) never read one mailbox at once. A source someone else is
   polling is skipped.
2. Log in and select the folder (:mod:`.imap_client`). A ``UIDVALIDITY``
   other than the one stored, or another mailbox or folder than the cursor
   was kept for, starts the cursor over at 0: every message is read again,
   and dedupe (``accept()``) makes the ones already stored duplicates.
3. ``UID SEARCH`` above ``last_uid``, at most ``MAIL_IN_POLL_BATCH`` of them,
   then ``RFC822.SIZE`` of each. For each message, in UID order, while the
   time budget (``MAIL_IN_POLL_SOURCE_SECONDS``) lasts: a message over
   ``MAIL_IN_MAX_MESSAGE_MB`` is recorded as ``too_large`` from its header
   block, without downloading its body; any other is fetched with
   ``BODY.PEEK[]``. Then ``deliver()`` with the source's id (its checks: mail
   switched on, the source still active, the storage quota, its hourly
   budget), which commits the row; only then the after-fetch action
   (``seen``, ``move``, ``delete``), and only then the cursor moves past the
   message. A crash in between leaves the cursor behind the message: the next
   run reads it again, finds it a duplicate, and applies the action.
4. A temporary refusal (budget, quota) ends the run for this source without
   counting as a failure; the rest waits for the next run.
5. A message the server will not give (a ``NO`` to its fetch, a form the
   poller cannot read, more than one command may take) fails the run. After
   :data:`STUCK_AFTER` such runs in a row on the same message, each with the
   whole run for it, and at least :data:`STUCK_MIN_SECONDS` after the first,
   the poller passes it: marked seen, never moved or
   deleted, named in the source's note and kept in ``state["passed"]``, and
   the cursor moves on. Only the read of the message counts: never the
   network, the run's time running out, a server-side refusal (``BAD``, RFC
   5530 codes) or the after-fetch action.

Each connection lives at most the run's time budget plus the longer of
:data:`CONNECTION_GRACE_SECONDS` and ``MAIL_IN_IMAP_COMMAND_SECONDS`` (the
command running when the budget ends keeps its own deadline), TLS handshake
and logout included.

Bookkeeping on the source row (written with ``UPDATE`` on the same session,
committed before each ``deliver()``, which needs a session with no pending
work): ``last_polled_at``, ``last_success_at``, ``state`` (``mailbox``,
``uidvalidity``, ``last_uid``), and on failure ``last_error`` (one readable
line, never the password) and ``consecutive_failures``. After
:data:`BACKOFF_AFTER` failures in a row the source is polled less often
(:func:`next_poll_at`), up to once an hour. The source's identity goes with
every message (``deliver(source_id=...)``), so per-source rules apply to it.
"""

from __future__ import annotations

import asyncio
import contextlib
import imaplib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import nulls_first, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core import secret_box
from specivo.core.config import get_settings
from specivo.core.error_text import describe_error
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.locks import try_advisory_lock
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import MailSource, MailSourceKind
from specivo.services.inbound_mail import health
from specivo.services.inbound_mail.intake import max_message_bytes, record_unreadable
from specivo.services.inbound_mail.parsing import delivered_to, header_prefix
from specivo.services.inbound_mail.settings import mail_in_enabled
from specivo.services.inbound_mail.sources.delivery import DeliveryRefusedError, deliver
from specivo.services.inbound_mail.sources.imap_client import (
    ERROR_MAX,
    CommandDeadlineError,
    Connector,
    ImapConfig,
    ImapError,
    LifetimeOverError,
    LiteralTooLargeError,
    Mailbox,
    describe_failure,
    failure_reason,
    open_connection,
    resolve_address,
)

logger = logging.getLogger(__name__)

#: ``secret_box`` purpose of an IMAP source's password.
IMAP_PASSWORD_PURPOSE = "mail-in-imap-password"  # noqa: S105 - a purpose label, not a password
#: Failures in a row after which a source is polled less often.
BACKOFF_AFTER = 3
#: The longest wait between two polls of a failing source, in seconds.
BACKOFF_MAX_SECONDS = 3600
#: The longest one command of "test connection" may take (it runs in the API process), in seconds.
CHECK_COMMAND_SECONDS = 20.0
#: The longest the whole "test connection" may take, in seconds.
CHECK_LIFETIME_SECONDS = 60.0
#: How long a connection may outlive the run's time budget (the command running then, the logout), in seconds.
CONNECTION_GRACE_SECONDS = 30.0
#: Runs in a row failing on the same message after which the poller passes it.
STUCK_AFTER = 3
#: And at least this long after the first of those runs, in seconds: a short outage, a slow
#: spell or a loop of ``poll`` commands never passes a message.
STUCK_MIN_SECONDS = 6 * 3600
#: Passed UIDs kept in the source's ``state``, the latest last.
PASSED_KEPT = 20

Clock = Callable[[], float]


@dataclass
class PollResult:
    """What one run did with one source."""

    source_id: int
    #: Messages stored.
    stored: int = 0
    #: Messages already there (dedupe).
    duplicates: int = 0
    #: Messages recorded as too large, from their headers.
    too_large: int = 0
    #: Why the run ended before the folder was read to its end: ``batch``, ``time``, or a refusal reason.
    stopped: str | None = None
    #: Why the source was not polled at all: ``busy``, ``backoff``, ``inactive``.
    skipped: str | None = None
    #: The failure recorded on the source.
    error: str | None = None
    #: UIDs passed after failing :data:`STUCK_AFTER` runs in a row (left in the mailbox, marked seen).
    passed: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class _Snapshot:
    id: int
    config: ImapConfig
    password: str = field(repr=False)
    state: dict[str, Any]


@dataclass
class _Run:
    snapshot: _Snapshot
    #: The checked address connected to (:func:`resolve_address`).
    address: str
    connect: Connector
    deadline: float
    clock: Clock
    result: PollResult
    #: When every connection of the run must be over (``time.monotonic``).
    end: float
    mailbox: Mailbox | None = None
    state: dict[str, Any] = field(default_factory=dict)
    #: The message being taken, and the first one this run took.
    current_uid: int | None = None
    first_uid: int | None = None

    @property
    def box(self) -> Mailbox:
        if self.mailbox is None:
            raise ImapError("The connection to the mailbox is gone", "network")
        return self.mailbox

    async def open(self) -> None:
        """Connect and log in (again, after a connection a refused literal ended)."""
        if self.mailbox is not None:
            await asyncio.to_thread(self.mailbox.close)
            self.mailbox = None
        self.mailbox = await asyncio.to_thread(
            Mailbox.open,
            self.snapshot.config,
            self.snapshot.password,
            timeout=get_settings().mail_in_imap_timeout_seconds,
            address=self.address,
            connect=self.connect,
            lifetime=max(self.end - time.monotonic(), 1.0),
        )

    async def close(self) -> None:
        if self.mailbox is not None:
            await asyncio.to_thread(self.mailbox.close)
            self.mailbox = None


class SourceConfigError(Exception):
    """The source's stored settings or password cannot be used."""


class StoreFailedError(Exception):
    """A message read from the mailbox could not be stored (disk); the cursor stays behind it."""


#: What a failure of the mailbox raises (recorded on the source); anything else is raised on.
_MAILBOX_ERRORS = (ImapError, OSError, EOFError, imaplib.IMAP4.error)


def config_of(source: MailSource) -> ImapConfig:
    """*source*'s settings; :class:`SourceConfigError` when they are not valid."""
    try:
        return ImapConfig.model_validate(source.config or {})
    except PydanticValidationError as exc:
        fields = ", ".join(sorted({str(e["loc"][0]) for e in exc.errors() if e.get("loc")})) or "config"
        raise SourceConfigError(f"The source's settings are not valid ({fields})") from None


def password_of(source: MailSource) -> str:
    """*source*'s password; :class:`SourceConfigError` when there is none or it cannot be read."""
    if not source.secret:
        raise SourceConfigError("The source has no password")
    try:
        return secret_box.decrypt(source.secret, IMAP_PASSWORD_PURPOSE)
    except secret_box.SecretUnreadableError:
        raise SourceConfigError("The stored password cannot be read (was SECRET_KEY changed?)") from None


def next_poll_at(source: MailSource) -> datetime | None:
    """When a failing *source* is due again; None when it is due at every run."""
    if source.consecutive_failures < BACKOFF_AFTER or source.last_polled_at is None:
        return None
    interval = get_settings().mail_in_poll_interval_seconds
    steps = source.consecutive_failures - BACKOFF_AFTER + 1
    delay = min(interval * 2**steps, BACKOFF_MAX_SECONDS)
    return source.last_polled_at + timedelta(seconds=delay)


async def _set(session: AsyncSession, source_id: int, **values: object) -> None:
    await session.execute(update(MailSource).where(MailSource.id == source_id).values(**values))
    await session.commit()


async def _record_failure(session: AsyncSession, source_id: int, error: str) -> None:
    await session.rollback()
    failures = await session.scalar(
        update(MailSource)
        .where(MailSource.id == source_id)
        .values(last_error=error, consecutive_failures=MailSource.consecutive_failures + 1)
        .returning(MailSource.consecutive_failures)
    )
    await session.commit()
    logger.warning("Mail source %d: polling failed: %s", source_id, error, extra={"source_id": source_id})
    await health.source_failed(session, source_id, int(failures or 0))


async def _record_success(session: AsyncSession, source_id: int, note: str | None) -> None:
    await _set(session, source_id, last_success_at=utcnow(), last_error=note, consecutive_failures=0)
    await health.source_recovered(session, source_id)


async def _start(session: AsyncSession, source_id: int, *, force: bool) -> tuple[_Snapshot | None, PollResult]:
    """Read *source_id* into a snapshot, or say why it is skipped (or recorded as failed)."""
    result = PollResult(source_id=source_id)
    source = await session.get(MailSource, source_id, populate_existing=True)
    if source is None or source.kind != MailSourceKind.IMAP.value or not source.is_active:
        result.skipped = "inactive"
        return None, result
    due = next_poll_at(source)
    if not force and due is not None and due > utcnow():
        result.skipped = "backoff"
        return None, result
    try:
        snapshot = _Snapshot(source.id, config_of(source), password_of(source), dict(source.state or {}))
    except SourceConfigError as exc:
        await _set(session, source_id, last_polled_at=utcnow())
        result.error = str(exc)
        await _record_failure(session, source_id, result.error)
        return None, result
    await session.commit()  # end the read: deliver() needs a session with no pending work
    return snapshot, result


async def _save_cursor(session: AsyncSession, run: _Run) -> None:
    await _set(session, run.snapshot.id, state=dict(run.state))


async def _open_folder(session: AsyncSession, run: _Run) -> None:
    config = run.snapshot.config
    uidvalidity, _count = await asyncio.to_thread(run.box.select, config.folder)
    stored = run.snapshot.state
    if stored.get("mailbox") == config.mailbox_key and stored.get("uidvalidity") == uidvalidity:
        run.state = dict(stored)
        return
    if stored:
        logger.info(
            "Mail source %d: the folder changed (UIDVALIDITY or settings): reading it again from the start",
            run.snapshot.id,
            extra={"source_id": run.snapshot.id},
        )
    run.state = {"mailbox": config.mailbox_key, "uidvalidity": uidvalidity, "last_uid": 0}
    await _save_cursor(session, run)


async def _reopen(run: _Run) -> None:
    """A new connection on the same folder, after the server sent a literal past the cap (that one cannot go on).

    Its failures are the connection's, never the message's.
    """
    uid, run.current_uid = run.current_uid, None
    await run.open()
    uidvalidity, _count = await asyncio.to_thread(run.box.select, run.snapshot.config.folder)
    if uidvalidity != run.state.get("uidvalidity"):
        raise ImapError("The folder changed while it was read; the next run reads it again", "folder_changed")
    run.current_uid = uid


async def _read(run: _Run, uid: int, size: int | None) -> tuple[bytes | None, int | None]:
    """Message *uid*: the whole of it, or only its header block and its size when it is over the cap.

    *size* is what the server announced (``RFC822.SIZE``), None when it did
    not: never trusted to be small. The fetch is bounded either way; a
    message that turns out longer is too large.
    """
    cap = max_message_bytes()
    if size is not None and size > cap:
        return await _header(run, uid), size
    try:
        raw = await asyncio.to_thread(run.box.fetch, uid)
    except LiteralTooLargeError:  # the server ignored the range and sent more
        await _reopen(run)
        return await _header(run, uid), max(size or 0, cap + 1)
    if raw is not None and len(raw) > cap:  # larger than announced
        return header_prefix(raw), max(len(raw), size or 0)
    if raw is None and await asyncio.to_thread(run.box.exists, uid):
        raise ImapError(f"The server answered the fetch of message {uid} in a form this poller cannot read")
    return raw, None


def _no_headers(run: _Run, uid: int) -> bytes:
    """A stand-in header block for a message whose header the server would not send within the bounds.

    Only Specivo's own field, naming the mailbox and the UID, so the row is
    one of its own (dedupe) and says where the message was; nothing of the
    message itself.
    """
    where = f"{run.snapshot.id}/{run.state.get('uidvalidity')}/{uid}"
    return f"X-Specivo-Imap-Message: {where}\r\n\r\n".encode("ascii")


async def _header(run: _Run, uid: int) -> bytes | None:
    """The header block of message *uid*; a stand-in when the server sent more than a header may be."""
    try:
        header = await asyncio.to_thread(run.box.fetch_header, uid)
    except LiteralTooLargeError:
        await _reopen(run)
        return _no_headers(run, uid)
    if header is None and await asyncio.to_thread(run.box.exists, uid):  # there, but not in a form we read
        return _no_headers(run, uid)
    return header


async def _take(session: AsyncSession, run: _Run, uid: int, size: int | None) -> None:
    """Deliver message *uid*, apply the after-fetch action, then move the cursor past it."""
    run.current_uid = uid  # a failure of the read counts against the message, nothing after it
    raw, declared = await _read(run, uid, size)
    run.current_uid = None
    if raw is not None:
        try:
            accepted = await deliver(
                session, raw, source_id=run.snapshot.id, envelope_to=delivered_to(raw), size=declared
            )
        except OSError as exc:  # the raw file could not be written; accept() rolled back
            raise StoreFailedError(f"Storing a message failed: {describe_error(exc)} (errno {exc.errno})") from exc
        if accepted.duplicate:
            run.result.duplicates += 1
        elif accepted.too_large:
            run.result.too_large += 1
        else:
            run.result.stored += 1
        if declared is not None or accepted.too_large:
            # Only its header was read (a duplicate too): never move or delete it, only mark it seen.
            await asyncio.to_thread(run.box.mark_seen, uid)
        else:
            await asyncio.to_thread(run.box.after_fetch, run.snapshot.config, uid)
    run.state["last_uid"] = uid
    run.state.pop("stuck", None)
    await _save_cursor(session, run)


def _attempts(run: _Run, uid: int) -> int:
    """How many runs in a row failed on message *uid*."""
    stuck = run.state.get("stuck")
    if isinstance(stuck, dict) and stuck.get("uid") == uid:
        return int(stuck.get("attempts", 0))
    return 0


def _stuck_since(run: _Run) -> datetime | None:
    """When the failed runs on the stuck message began; None when the state does not say it readably."""
    stuck = run.state.get("stuck")
    try:
        since = datetime.fromisoformat(str(stuck["since"]))  # type: ignore[index]
    except KeyError, TypeError, ValueError:
        return None
    return since if since.tzinfo is not None else None


def _due_to_pass(run: _Run, uid: int) -> bool:
    """Message *uid* failed :data:`STUCK_AFTER` runs in a row, the first :data:`STUCK_MIN_SECONDS` ago."""
    since = _stuck_since(run)
    if _attempts(run, uid) < STUCK_AFTER or since is None:
        return False
    return (utcnow() - since).total_seconds() >= STUCK_MIN_SECONDS


def _counts_against_message(exc: BaseException) -> bool:
    """A failure of the message itself, not of the network, the server, the folder or the run's time."""
    if isinstance(exc, LifetimeOverError):
        return False
    if isinstance(exc, LiteralTooLargeError | CommandDeadlineError):
        return True
    return isinstance(exc, ImapError) and exc.reason == "imap_error"


async def _count_failure(session: AsyncSession, run: _Run, exc: BaseException) -> None:
    """Count *exc* against the message it happened on, when the run had all its time for it."""
    uid = run.current_uid
    if uid is None or uid != run.first_uid or not _counts_against_message(exc):
        return
    attempts = _attempts(run, uid)
    since = _stuck_since(run) if attempts else None  # unreadable: the wait starts over now
    run.state["stuck"] = {"uid": uid, "attempts": attempts + 1, "since": (since or utcnow()).isoformat()}
    await session.rollback()
    await _save_cursor(session, run)


async def _pass(session: AsyncSession, run: _Run, uid: int) -> None:
    """Move the cursor past message *uid*, which failed :data:`STUCK_AFTER` runs in a row; it stays in the mailbox."""
    with contextlib.suppress(*_MAILBOX_ERRORS):  # the note says it was passed; marking it is a courtesy
        await asyncio.to_thread(run.box.mark_seen, uid)
    logger.warning(
        "Mail source %d: passed UID %d after %d failed runs",
        run.snapshot.id,
        uid,
        STUCK_AFTER,
        extra={"source_id": run.snapshot.id},
    )
    # A row in the message log, so administrators see it (metadata only: nothing could be read).
    reference = f"{run.state.get('mailbox', '')}:{run.state.get('uidvalidity', '')}:{uid}"
    await record_unreadable(session, source_id=run.snapshot.id, reference=reference)
    run.result.passed.append(uid)
    run.state["passed"] = [*run.state.get("passed", []), uid][-PASSED_KEPT:]
    run.state["last_uid"] = uid
    run.state.pop("stuck", None)
    await _save_cursor(session, run)


async def _read_folder(session: AsyncSession, run: _Run) -> None:
    await _open_folder(session, run)
    batch = get_settings().mail_in_poll_batch
    last_uid = int(run.state.get("last_uid", 0))
    box = run.box
    uids = await asyncio.to_thread(box.uids_after, last_uid, batch + 1, seconds=run.deadline - run.clock())
    run.result.stopped = box.search_stopped
    if box.empty_through is not None:  # nothing there up to it: the next run starts past it
        run.state["last_uid"] = box.empty_through
        await _save_cursor(session, run)
    if len(uids) > batch:
        uids, run.result.stopped = uids[:batch], "batch"
    sizes = await _sizes(run, uids)
    for uid in uids:
        if run.clock() >= run.deadline:
            run.result.stopped = "time"
            return
        if _due_to_pass(run, uid):
            await _pass(session, run, uid)
            continue
        run.first_uid = uid if run.first_uid is None else run.first_uid
        try:
            await _take(session, run, uid, sizes.get(uid))
        except DeliveryRefusedError as exc:
            await session.rollback()
            run.result.stopped = exc.reason
            return


async def _sizes(run: _Run, uids: list[int]) -> dict[int, int]:
    """The announced sizes; none when the server refuses the batch (one bad message must not stall the rest).

    Without a size each message is fetched with the same bounded fetch.
    """
    try:
        return await asyncio.to_thread(run.box.sizes, uids)
    except ImapError as exc:
        if exc.reason != "imap_error":
            raise
        logger.info("Mail source %d: sizes refused, fetching without them", run.snapshot.id)
        return {}


def _refusal_note(reason: str | None) -> str | None:
    notes = {
        "storage_full": "Paused: the incoming mail storage quota is reached",
        "storage_busy": "Paused: the incoming mail storage was busy",
        "source_budget": "Paused: the source delivered its hourly budget of messages",
    }
    return notes.get(reason or "")


def _passed_note(result: PollResult) -> str | None:
    if not result.passed:
        return None
    uids = ", ".join(map(str, result.passed))
    return f"Passed UID {uids} after {STUCK_AFTER} failed runs; left in the mailbox, marked seen"


def _note(result: PollResult) -> str | None:
    return _refusal_note(result.stopped) or _passed_note(result)


async def _poll(
    session: AsyncSession,
    snapshot: _Snapshot,
    result: PollResult,
    *,
    deadline: float,
    clock: Clock,
    connect: Connector,
    lifetime: float,
) -> None:
    await _set(session, snapshot.id, last_polled_at=utcnow())
    run: _Run | None = None
    try:
        address = await resolve_address(snapshot.config)
        run = _Run(snapshot, address, connect, deadline, clock, result, time.monotonic() + lifetime)
        await run.open()
        await _read_folder(session, run)
    except StoreFailedError as exc:
        result.error = str(exc)
    except _MAILBOX_ERRORS as exc:
        result.error = describe_failure(exc, snapshot.config, snapshot.password)
        if run is not None:
            await _count_failure(session, run, exc)
    finally:
        if run is not None:
            await run.close()
    if result.error is not None:
        passed = _passed_note(result)
        result.error = result.error if passed is None else f"{passed}. {result.error}"[:ERROR_MAX]
        await _record_failure(session, snapshot.id, result.error)
    elif result.stopped not in ("disabled", "inactive_source"):
        await _record_success(session, snapshot.id, _note(result))


async def poll_source(
    session: AsyncSession,
    source_id: int,
    *,
    lock_engine: AsyncEngine,
    deadline: float | None = None,
    force: bool = False,
    clock: Clock = time.monotonic,
    connect: Connector | None = None,
) -> PollResult:
    """One run of IMAP source *source_id* (module docstring). Commits.

    *lock_engine* gives the connection that holds the per-source lock.
    *deadline* (on *clock*) ends the run earlier than the source's own time
    budget. *force* polls a failing source before its back-off ran out (the
    ``poll`` command). *connect* opens the IMAP connection (a test passes a
    stub). A failure of the mailbox is recorded on the source and returned in
    :attr:`PollResult.error`; a database error is raised.
    """
    now = clock()
    budget = now + get_settings().mail_in_poll_source_seconds
    until = budget if deadline is None else min(budget, deadline)
    # The command running when the budget ends keeps its own deadline (a large fetch on a slow line).
    lifetime = until - now + max(CONNECTION_GRACE_SECONDS, get_settings().mail_in_imap_command_seconds)
    # The lock first, then the read: a snapshot taken before it could hold a cursor another poll moved since.
    async with try_advisory_lock(lock_engine, int(LockNamespace.MAIL_IN_SOURCE_POLL), source_id) as acquired:
        if not acquired:
            return PollResult(source_id=source_id, skipped="busy")
        snapshot, result = await _start(session, source_id, force=force)
        if snapshot is not None:
            await _poll(
                session,
                snapshot,
                result,
                deadline=until,
                clock=clock,
                connect=connect or open_connection,
                lifetime=lifetime,
            )
    return result


_INTERNAL_ERROR = "Internal error while polling (see the worker log)"


async def _record_internal_failure(session: AsyncSession, source_id: int) -> None:
    """Put an unexpected failure on the source too, so it shows and backs off like any other."""
    try:
        await _set(session, source_id, last_polled_at=utcnow())
        await _record_failure(session, source_id, _INTERNAL_ERROR)
    except Exception:
        await session.rollback()
        logger.exception("Mail source %d: the failure could not be recorded", source_id)


async def due_source_ids(session: AsyncSession) -> list[int]:
    """The active IMAP sources, the longest unpolled first."""
    stmt = (
        select(MailSource.id)
        .where(MailSource.kind == MailSourceKind.IMAP.value, MailSource.is_active.is_(True))
        .order_by(nulls_first(MailSource.last_polled_at.asc()), MailSource.id)
    )
    ids = list((await session.execute(stmt)).scalars().all())
    await session.commit()
    return ids


async def poll_all(
    session: AsyncSession,
    *,
    lock_engine: AsyncEngine,
    run_seconds: float,
    clock: Clock = time.monotonic,
    connect: Connector | None = None,
) -> list[PollResult]:
    """One run over every active IMAP source, for at most *run_seconds*; nothing while incoming mail is off.

    One source failing (even with a database error) does not stop the
    others. The sources not reached in time come first in the next run.
    """
    if not await mail_in_enabled(session):
        await session.commit()
        return []
    deadline = clock() + run_seconds
    results: list[PollResult] = []
    for source_id in await due_source_ids(session):
        if clock() >= deadline:
            break
        try:
            results.append(
                await poll_source(
                    session, source_id, lock_engine=lock_engine, deadline=deadline, clock=clock, connect=connect
                )
            )
        except Exception:
            await session.rollback()
            logger.exception("Mail source %d: the poll failed", source_id, extra={"source_id": source_id})
            results.append(PollResult(source_id=source_id, error=_INTERNAL_ERROR))
            await _record_internal_failure(session, source_id)
        if results[-1].stopped == "disabled":
            break
    return results


@dataclass(frozen=True)
class ConnectionCheck:
    """The answer of :func:`check_connection`."""

    ok: bool
    error: str | None = None
    #: Machine code of the failure (``imap_client.failure_reason``).
    reason: str | None = None
    #: How many messages the folder holds.
    messages: int | None = None


async def check_connection(source: MailSource, *, connect: Connector | None = None) -> ConnectionCheck:
    """Log in to *source*'s mailbox and select its folder, fetching nothing; nothing is written."""
    try:
        config = config_of(source)
        password = password_of(source)
    except SourceConfigError as exc:
        return ConnectionCheck(ok=False, error=str(exc), reason="config")
    timeout = get_settings().mail_in_imap_timeout_seconds
    try:
        address = await resolve_address(config)
    except ImapError as exc:
        return ConnectionCheck(ok=False, error=describe_failure(exc, config, password), reason=exc.reason)

    def _check() -> int:
        mailbox = Mailbox.open(
            config,
            password,
            timeout=timeout,
            address=address,
            connect=connect or open_connection,
            command_seconds=CHECK_COMMAND_SECONDS,
            lifetime=CHECK_LIFETIME_SECONDS,
        )
        try:
            _uidvalidity, count = mailbox.select(config.folder)
            return count
        finally:
            mailbox.close()

    try:
        count = await asyncio.to_thread(_check)
    except _MAILBOX_ERRORS as exc:
        return ConnectionCheck(ok=False, error=describe_failure(exc, config, password), reason=failure_reason(exc))
    return ConnectionCheck(ok=True, messages=count)
