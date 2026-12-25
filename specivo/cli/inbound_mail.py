"""Incoming mail by hand: feed a raw message (``.eml`` file), or poll the IMAP sources once.

``ingest FILE`` runs the same delivery checks as a source (incoming mail must
be on; the storage quota) and stores the message as the HTTP source would,
then queues it for processing. It prints the message id, or that the message
was a duplicate. ``--source`` names the source it is recorded as coming
through (its id or its name; the source must be active, and its hourly budget
counts), else none. A message fed in without a source has its
``Authentication-Results`` headers ignored unless ``--trust-auth-results`` is
given (only for mail that came through the operator's own receiving server; a
source uses its own setting). ``--wait`` then waits for the worker to finish it and
prints the outcome (status and reason), for at most ``--timeout`` seconds.
``-`` reads the message from standard input.

``poll`` runs the IMAP poller once over every active IMAP source, as the
``poll_mail_sources`` task does, or with ``--source`` over that one only (even
while it backs off after failures). It prints what each source did.

Exit status: 0 when the message was stored (or was a duplicate) and, with
``--wait``, finished, or when every source polled without an error; 1 when it
was refused, a source failed or the run failed; 2 when the wait timed out.

Usage:
    python -m specivo.cli.inbound_mail ingest message.eml
    python -m specivo.cli.inbound_mail ingest message.eml --source "Postfix pipe" --wait
    python -m specivo.cli.inbound_mail ingest message.eml --trust-auth-results
    python -m specivo.cli.inbound_mail poll --source "Support mailbox"
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from specivo.models.inbound_mail import MailSource
    from specivo.services.inbound_mail.sources.imap import PollResult

logger = logging.getLogger("specivo.cli.inbound_mail")

_POLL_SECONDS = 0.5
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_TIMEOUT = 2


def _read_message(name: str) -> bytes:
    if name == "-":
        return sys.stdin.buffer.read()
    return Path(name).read_bytes()


async def _find_source(session: AsyncSession, ref: str) -> MailSource:
    from specivo.core.exceptions import NotFoundError
    from specivo.services.inbound_mail.sources.admin import MailSourceService

    service = MailSourceService()
    if ref.isdigit():
        try:
            return await service.get(session, int(ref))
        except NotFoundError:
            pass
    found = await service.find_by_name(session, ref)
    if len(found) == 1:
        return found[0]
    if found:
        raise LookupError(f"{len(found)} sources are named {ref!r}; give the source id instead")
    raise LookupError(f"no source {ref!r}")


async def _wait(session: AsyncSession, message_id: int, wait_seconds: float) -> int:
    from sqlalchemy import select

    from specivo.models.inbound_mail import FINAL_STATUSES, InboundMessage, InboundStatus

    deadline = time.monotonic() + wait_seconds
    while True:
        stmt = (
            select(InboundMessage.status, InboundMessage.reason, InboundMessage.next_attempt_at)
            .where(InboundMessage.id == message_id)
            .execution_options(populate_existing=True)
        )
        # Each statement sees what committed before it (read committed): no new transaction needed.
        row = (await session.execute(stmt)).one()
        finished = row.status in FINAL_STATUSES or (row.status == InboundStatus.FAILED and row.next_attempt_at is None)
        if finished:
            logger.info("Outcome: %s%s", row.status, f" ({row.reason})" if row.reason else "")
            return EXIT_OK
        if time.monotonic() >= deadline:
            logger.info("Still %s after %ss; is the worker running?", row.status, wait_seconds)
            return EXIT_TIMEOUT
        await asyncio.sleep(_POLL_SECONDS)


async def ingest(
    session: AsyncSession,
    raw: bytes,
    *,
    source_ref: str | None,
    wait: bool,
    wait_seconds: float,
    trust_auth_results: bool = False,
) -> int:
    """Deliver *raw* on *session* (module docstring; commits); returns the exit status."""
    from specivo.services.inbound_mail.sources.delivery import DeliveryRefusedError, deliver

    try:
        source = await _find_source(session, source_ref) if source_ref else None
    except LookupError as exc:
        logger.error("%s", exc)
        return EXIT_FAILED
    try:
        accepted = await deliver(
            session,
            raw,
            source_id=source.id if source is not None else None,
            trust_auth_results=trust_auth_results,
        )
    except DeliveryRefusedError as exc:
        await session.rollback()
        logger.error("Refused: %s%s", exc.reason, " (temporary: try again later)" if exc.temporary else "")
        return EXIT_FAILED
    if accepted.duplicate:
        logger.info("Duplicate of message %d: nothing stored", accepted.message_id)
        return EXIT_OK
    if accepted.too_large:
        logger.info("Message %d recorded as too large: nothing stored", accepted.message_id)
        return EXIT_OK
    logger.info("Stored as message %d", accepted.message_id)
    if not wait:
        return EXIT_OK
    return await _wait(session, accepted.message_id, wait_seconds)


def _report(result: PollResult) -> None:
    if result.skipped:
        logger.info("Source %d: skipped (%s)", result.source_id, result.skipped)
        return
    line = (
        f"Source {result.source_id}: {result.stored} stored, {result.duplicates} duplicate(s), "
        f"{result.too_large} too large"
    )
    if result.stopped:
        line += f"; stopped early ({result.stopped}), the rest waits for the next run"
    if result.error:
        logger.error("%s; failed: %s", line, result.error)
    else:
        logger.info("%s", line)


async def poll(session: AsyncSession, *, source_ref: str | None, lock_engine: AsyncEngine) -> int:
    """Poll the IMAP sources once (module docstring; commits); returns the exit status."""
    from specivo.services.inbound_mail.settings import mail_in_enabled
    from specivo.services.inbound_mail.sources.imap import poll_all, poll_source
    from specivo.tasks.inbound_mail import POLL_RUN_SECONDS

    if not await mail_in_enabled(session):
        logger.error("Incoming mail is switched off: nothing polled")
        return EXIT_FAILED
    if source_ref:
        try:
            source = await _find_source(session, source_ref)
        except LookupError as exc:
            logger.error("%s", exc)
            return EXIT_FAILED
        results = [await poll_source(session, source.id, lock_engine=lock_engine, force=True)]
    else:
        results = await poll_all(session, lock_engine=lock_engine, run_seconds=POLL_RUN_SECONDS)
        if not results:
            logger.info("No active IMAP source")
    for result in results:
        _report(result)
    return EXIT_FAILED if any(r.error for r in results) else EXIT_OK


async def _main(raw: bytes, *, source_ref: str | None, wait: bool, wait_seconds: float, trust: bool) -> int:
    from specivo.core.database import get_session_factory

    async with get_session_factory()() as session:
        return await ingest(
            session, raw, source_ref=source_ref, wait=wait, wait_seconds=wait_seconds, trust_auth_results=trust
        )


async def _main_poll(source_ref: str | None) -> int:
    from specivo.core.database import get_engine, get_session_factory

    async with get_session_factory()() as session:
        return await poll(session, source_ref=source_ref, lock_engine=get_engine())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Feed raw messages to incoming mail by hand.")
    commands = parser.add_subparsers(dest="command", required=True)
    feed = commands.add_parser("ingest", help="Store one .eml file as an incoming message and queue it.")
    feed.add_argument("file", help="The raw message (.eml), or - for standard input.")
    feed.add_argument("--source", help="The source (id or name) to record it as coming through.")
    feed.add_argument("--wait", action="store_true", help="Wait for the worker and print the outcome.")
    feed.add_argument("--timeout", type=float, default=60.0, help="Seconds to wait with --wait (default 60).")
    feed.add_argument(
        "--trust-auth-results",
        action="store_true",
        help=(
            "Read the message's Authentication-Results headers (from the servers named in the settings). "
            "Off by default; only for mail that came through your own receiving server. Not with --source: "
            "a source uses its own setting."
        ),
    )
    run = commands.add_parser("poll", help="Poll the IMAP sources once.")
    run.add_argument("--source", help="Poll only this source (id or name), even while it backs off.")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "ingest" and args.trust_auth_results and args.source:
        parser.error("--trust-auth-results is for a message without --source: a source uses its own setting")
    if args.command == "poll":
        run = _main_poll(args.source)
    else:
        try:
            raw = _read_message(args.file)
        except OSError as exc:
            logger.error("Cannot read %s: %s", args.file, exc.strerror or type(exc).__name__)
            sys.exit(EXIT_FAILED)
        run = _main(
            raw, source_ref=args.source, wait=args.wait, wait_seconds=args.timeout, trust=args.trust_auth_results
        )
    try:
        sys.exit(asyncio.run(run))
    except Exception as exc:  # pragma: no cover - CLI surface
        from specivo.core.error_text import describe_error

        # Never the raw text of a database error: it can quote the statement's parameters.
        logger.error("The run failed: %s", describe_error(exc))
        logger.debug("Details", exc_info=True)
        sys.exit(EXIT_FAILED)


if __name__ == "__main__":
    main()
