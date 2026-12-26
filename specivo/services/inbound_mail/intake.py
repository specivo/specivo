"""``accept()``: the one entry point every mail source calls.

1. A message over ``MAIL_IN_MAX_MESSAGE_MB`` is recorded as ``rejected /
   too_large`` with its header fields only; its bytes are not stored. A
   source that knows the size before downloading (IMAP ``RFC822.SIZE``)
   passes only the header block and the size (*size*).
2. Only the header block is read here, for the dedupe key
   (:func:`~specivo.services.inbound_mail.parsing.message_id_hash`) and the log
   fields.
3. A row with the same bytes (``raw_sha256``) already there is a
   redelivery: nothing is stored and nothing is processed again (the first
   copy keeps its row and outcome); if that row still needs its file and the
   file is gone (a commit whose acknowledgement was lost removed it), the
   file is written again. Otherwise the row is inserted under the dedupe key.
   The ``Message-ID`` is the sender's word, so a row with the same key but
   other bytes does not suppress this one: it is stored as a message of its
   own, under :func:`~specivo.services.inbound_mail.parsing.content_key`.
4. The raw bytes go to ``MAIL_IN_STORAGE_DIR`` (named by their SHA-256, mode
   0600) before the commit, and the file is removed again if the transaction
   fails.
5. The commit, then ``process_inbound_message`` is queued after it.

A source acknowledges the mail to its origin (marks it seen, answers 202)
only after :func:`accept` returned: by then the row has committed.

:func:`record_unreadable` is the other entry point: a message the source
could not read at all (an IMAP message passed over after failing several
runs) gets a ``rejected / unreadable`` row with whatever metadata is known,
so administrators see it in the log. Nothing is stored or processed.

:func:`accept` commits the session itself, so call it on a session with no
other pending work.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import (
    ADDRESS_MAX,
    ENVELOPE_TO_MAX,
    FINAL_STATUSES,
    InboundMessage,
    InboundReason,
    InboundStatus,
    MailSource,
)
from specivo.services.inbound_mail import hand_off, storage
from specivo.services.inbound_mail.parsing import clean_text, content_key, message_id_hash, read_headers

logger = logging.getLogger(__name__)

_MB = 1024 * 1024


class InactiveSourceError(ValueError):
    """The source is switched off: it must not deliver mail."""


@dataclass(frozen=True, slots=True)
class Accepted:
    """What :func:`accept` did with a message."""

    #: The message's row: the new one, or the first copy's for a duplicate.
    message_id: int
    duplicate: bool = False
    #: Over the cap: recorded as ``rejected / too_large`` (nothing stored, nothing queued).
    #: Also set on a duplicate, from this copy's size.
    too_large: bool = False


def max_message_bytes() -> int:
    """The largest message accepted, in bytes (``MAIL_IN_MAX_MESSAGE_MB``)."""
    return get_settings().mail_in_max_message_mb * _MB


def _envelope_to(values: Sequence[str]) -> list[str]:
    cleaned = (clean_text(v, ADDRESS_MAX) for v in itertools.islice(values, ENVELOPE_TO_MAX))
    return [v for v in cleaned if v]


def _envelope_from(value: str | None) -> str | None:
    """The reverse path: ``""`` for the null sender (``<>``, a bounce), None when the source did not say."""
    if value is None:
        return None
    if value.strip() in ("", "<>"):
        return ""
    return clean_text(value, ADDRESS_MAX)


def _row_values(
    raw: bytes,
    *,
    source_id: int | None,
    trust_auth_results: bool,
    envelope_from: str | None,
    envelope_to: Sequence[str],
    size: int | None = None,
) -> dict[str, object]:
    headers = read_headers(raw)
    raw_sha256 = hashlib.sha256(raw).hexdigest()
    full_size = len(raw) if size is None else max(size, len(raw))
    too_large = full_size > max_message_bytes()
    values: dict[str, object] = {
        "source_id": source_id,
        "trust_auth_results": trust_auth_results,
        "received_at": utcnow(),
        "message_id_hash": message_id_hash(headers.message_id, raw),
        "message_id": headers.message_id,
        "raw_sha256": raw_sha256,
        "raw_size": full_size,
        "raw_path": None if too_large else storage.file_name(raw_sha256),
        "envelope_from": _envelope_from(envelope_from),
        "envelope_to": _envelope_to(envelope_to),
        "from_address": headers.from_address,
        "from_name": headers.from_name,
        "subject": headers.subject,
        "status": InboundStatus.RECEIVED.value,
    }
    if too_large:
        values |= {
            "status": InboundStatus.REJECTED.value,
            "reason": InboundReason.TOO_LARGE.value,
            "processed_at": values["received_at"],
        }
    return values


async def _insert(session: AsyncSession, values: dict[str, object]) -> int | None:
    """Insert the row; None when a row with its ``message_id_hash`` is already there."""
    stmt = (
        pg_insert(InboundMessage)
        .values(**values)
        .on_conflict_do_nothing(constraint="uq_inbound_messages_message_id_hash")
        .returning(InboundMessage.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _existing(session: AsyncSession, key: str) -> tuple[int, str]:
    found = (
        await session.execute(
            select(InboundMessage.id, InboundMessage.raw_sha256).where(InboundMessage.message_id_hash == key)
        )
    ).one_or_none()
    if found is None:  # pragma: no cover - the conflicting row cannot vanish: rows are only purged after months
        raise LookupError("duplicate message row not found")
    return int(found.id), str(found.raw_sha256)


async def _exact_copy(session: AsyncSession, raw_sha256: str) -> InboundMessage | None:
    """The oldest row holding exactly these bytes, if any."""
    found: InboundMessage | None = await session.scalar(
        select(InboundMessage).where(InboundMessage.raw_sha256 == raw_sha256).order_by(InboundMessage.id).limit(1)
    )
    return found


async def _restore_file(row: InboundMessage, raw: bytes) -> None:
    """Write the file of an unfinished row again when it is gone (its first commit's acknowledgement was lost)."""
    if row.raw_path is None or row.status in FINAL_STATUSES:
        return
    if await asyncio.to_thread(storage.raw_exists, row.raw_path):
        return
    await asyncio.to_thread(storage.write_raw, raw, row.raw_sha256)
    logger.info("Inbound message %d: its raw file was missing and is written again", row.id)


async def _insert_or_find(session: AsyncSession, values: dict[str, object], raw: bytes) -> tuple[int, bool]:
    """The new row's id and False, or the earlier copy's id and True for a redelivery (same bytes)."""
    copy = await _exact_copy(session, str(values["raw_sha256"]))
    if copy is not None:
        await _restore_file(copy, raw)
        return copy.id, True
    row_id = await _insert(session, values)
    if row_id is not None:
        return row_id, False
    key, raw_sha256 = str(values["message_id_hash"]), str(values["raw_sha256"])
    existing_id, existing_sha256 = await _existing(session, key)
    if existing_sha256 == raw_sha256:
        return existing_id, True
    # Same Message-ID, other bytes: never let an earlier (possibly forged) message suppress this one.
    values["message_id_hash"] = content_key(key, raw_sha256)
    row_id = await _insert(session, values)
    if row_id is None:
        return (await _existing(session, str(values["message_id_hash"])))[0], True
    logger.info(
        "Inbound message %d: its Message-ID is already used by message %d with other content; stored separately",
        row_id,
        existing_id,
        extra={"inbound_message_id": row_id, "other_inbound_message_id": existing_id},
    )
    return row_id, False


async def accept(
    session: AsyncSession,
    raw: bytes,
    *,
    source: MailSource | None = None,
    envelope_from: str | None = None,
    envelope_to: Sequence[str] = (),
    size: int | None = None,
    trust_auth_results: bool = False,
) -> Accepted:
    """Store *raw* as a new inbound message, or recognise it as a duplicate. Commits.

    *source* is the source it came through (None for a file fed in by hand);
    *envelope_from* / *envelope_to* are what the source's MTA reported. A source
    that does not know the reverse path passes None: ``""`` and ``"<>"`` mean the
    null sender, which classifies the message as a bounce. *size* is the
    whole message's size when *raw* holds only its header block, for a
    message the source knows to be over the cap without downloading it; it
    must then be over the cap (``ValueError`` otherwise). Whether the
    message's ``Authentication-Results`` headers are read is fixed now: the
    source's ``trust_auth_results``, or for a file fed in by hand
    *trust_auth_results* (off unless the operator says so). Raises
    :class:`InactiveSourceError` for a switched-off source, and the storage or
    database error when the message could not be stored (the source must then
    not acknowledge it, so its origin delivers it again).
    """
    if source is not None and not source.is_active:
        raise InactiveSourceError(f"mail source {source.id} is not active")
    if size is not None and size <= max_message_bytes():
        raise ValueError("size is only for a message over the cap, passed as its header block")
    # Hashing up to the size cap and reading the header block is CPU work: off the event loop.
    values = await asyncio.to_thread(
        _row_values,
        raw,
        source_id=source.id if source is not None else None,
        trust_auth_results=source.trust_auth_results if source is not None else trust_auth_results,
        envelope_from=envelope_from,
        envelope_to=list(itertools.islice(envelope_to, ENVELOPE_TO_MAX)),
        size=size,
    )
    row_id, duplicate = await _insert_or_find(session, values, raw)
    if duplicate:
        await session.commit()
        logger.info("Inbound message is a duplicate of %d", row_id, extra={"inbound_message_id": row_id})
        return Accepted(message_id=row_id, duplicate=True, too_large=values["raw_path"] is None)
    if values["raw_path"] is None:
        await session.commit()
        logger.info(
            "Inbound message %d rejected: too large (%d bytes)",
            row_id,
            values["raw_size"],
            extra={"inbound_message_id": row_id, "status": "rejected", "reason": "too_large"},
        )
        from specivo.services.inbound_mail.notices import send_core_refusal

        await send_core_refusal(session, row_id, InboundReason.TOO_LARGE, raw=raw)
        return Accepted(message_id=row_id, too_large=True)
    await _store_and_commit(session, raw, row_id, str(values["raw_sha256"]))
    logger.info(
        "Inbound message %d stored (%d bytes)",
        row_id,
        len(raw),
        extra={"inbound_message_id": row_id, "source_id": values["source_id"], "status": "received"},
    )
    return Accepted(message_id=row_id)


async def _store_and_commit(session: AsyncSession, raw: bytes, row_id: int, raw_sha256: str) -> None:
    """Write the raw file, queue processing and commit; on any failure undo both and raise."""
    created = False
    name = storage.file_name(raw_sha256)
    try:
        name, created = await asyncio.to_thread(storage.write_raw, raw, raw_sha256)
        hand_off.queue_after_commit(session, [row_id])
        await session.commit()
    except BaseException:
        # The file first (a quick unlink, no await): a cancelled task may not get past the rollback.
        if created:
            storage.delete_raw(name)
        await session.rollback()
        raise


async def record_unreadable(
    session: AsyncSession,
    *,
    source_id: int,
    reference: str,
    size: int | None = None,
    header: bytes = b"",
) -> int | None:
    """Record a message source *source_id* could not read as ``rejected / unreadable`` (metadata only). Commits.

    *reference* names the message at its origin (for IMAP the mailbox, its
    ``UIDVALIDITY`` and the UID), so recording it again does nothing; *header*
    is its header block when the source got that far. Returns the new row's
    id, or None when it was recorded before.
    """
    headers = read_headers(header)
    now = utcnow()
    values: dict[str, object] = {
        "source_id": source_id,
        "received_at": now,
        "message_id_hash": hashlib.sha256(f"unreadable:{source_id}:{reference}".encode()).hexdigest(),
        "message_id": headers.message_id,
        "raw_sha256": hashlib.sha256(header).hexdigest(),
        "raw_size": max(size or 0, len(header)),
        "raw_path": None,
        "from_address": headers.from_address,
        "from_name": headers.from_name,
        "subject": headers.subject,
        "status": InboundStatus.REJECTED.value,
        "reason": InboundReason.UNREADABLE.value,
        "processed_at": now,
    }
    row_id = await _insert(session, values)
    await session.commit()
    if row_id is not None:
        logger.info(
            "Inbound message %d recorded as unreadable",
            row_id,
            extra={"inbound_message_id": row_id, "source_id": source_id, "status": "rejected", "reason": "unreadable"},
        )
    return row_id
