"""Serving a meeting's recording on its own routes, and their audit rows.

``GET /projects/{key}/meetings/{n}/media/stream/`` plays the recording,
inline, with range requests; ``GET .../media/download/`` sends the same file
as a download. Both are for everyone who may open the meeting. Which file,
and for whom, is decided by ``meeting_media_access.media_file`` alone; this
module finds the meeting, finds the file and writes the audit rows. The
routes build the response (``specivo.api.file_responses``).

The meeting is found as every meetings read finds it
(``meeting_lookup.find_meeting``): the module and ``view_meetings`` (404),
then a meeting the reader may open (404; for an agent acting for a person,
both may). An agent's 404 that only its person caused is audited
(``on_behalf_of_refused`` with ``view_meetings``; section 7, rule 8 of the
meetings design). The file is then found in one query, by the meeting's
recording id and only as an attachment of this meeting. A meeting without a
recording, a file that is not the meeting's, and a file missing on disk are
all the same 404 as a meeting that does not exist.

Audit, ids only (never the file name), only for a ``GET`` (``HEAD`` sends no
file). Rows are decided and written before the response starts, never held
for the end of the transfer: a long download or a paused player must not
delay its row, and a worker killed mid-transfer must not lose it.

- ``meeting_media_played``: one row per caller (user and API key; ``-`` for
  a browser session, so a key counts apart from its owner's session),
  recording, client address (``rate_limit_subject``: an IPv6 /64 is one)
  and UTC hour, for any ``GET`` of the stream. A player fetches a recording
  in many range requests, so the rows go through the shared audit throttle
  (``audit_throttle``) with :data:`PLAYED_POLICY`: the requests left out are
  not counted. A second address in the same hour is a row of its own, so
  playing from somewhere else leaves a trace. At most
  ``audit_address_cap.MAX_ADDRESS_ROWS`` addresses per caller, recording and
  hour get rows of their own; further addresses are counted, with their
  addresses, under one key per caller, recording and hour
  (:data:`SPREAD_POLICY`; ``details.address_cap`` on its rows), so rotating
  addresses cannot flood the table. While Valkey cannot be asked,
  each worker keeps the hour's window itself (``local_fallback``): at most
  one row per worker and key, never none (the address cap needs Valkey).
- ``meeting_media_downloaded``: one row per download. A download manager or
  a resumed download sends several range requests; the request whose
  answer carries the file's first byte is the download. Which request that
  is, is decided by the parser that serves the bytes
  (``core.http_ranges.bytes_sent``, Starlette's own): no ``Range``,
  an ``If-Range``, or resolved ranges that include byte 0 (a suffix range
  reaching the start, byte 0 in any part of a multi-range header, more
  ranges than are served apart). Repeats of a key within a minute
  (:data:`DOWNLOAD_POLICY`: user, API key, recording, address group) are
  counted into the next row (``details.suppressed``) instead of written, so
  a loop of one-byte downloads cannot flood the table. While Valkey cannot
  be asked, each worker keeps the window and the count itself
  (``local_fallback``): one row per worker, key and window, the repeats it
  left out counted on that worker's next row of the key.

  Every other ``GET`` of the download route (a range that starts past byte
  0: the rest of a split download, or almost all of the file without its
  first byte) writes a row too, with ``details.partial`` set, throttled per
  key and hour (:data:`PARTIAL_POLICY`), its repeats counted. So no part of
  the file leaves the download route without a row.

A header answered 400 or 416 sends nothing; it writes a played row (any
``GET`` of a stream that plays) but no download row. Both events are besides the
generic ``api_request`` / ``api_key_used`` rows an API key's requests get.

Every ``GET`` the reader may have also takes one of their stream slots
(``meeting_media_limits.take_stream_slot``, ``MEETING_MEDIA_MAX_STREAMS_PER_USER``;
an agent counts for its person) after the meeting and the file are found and
before its audit row is written: one past the cap is 429
``media_streams_busy`` and writes no row (a client that retries would fill
the log). The response holds the slot (:attr:`ServedFile.hold`) until its
body ends, fails or the client goes away; a failed audit write gives it back
at once. A ``HEAD`` takes none. While it holds the slot the response keeps a
pace (``meeting_media_pace``): a download at least
``MEETING_MEDIA_MIN_BYTES_PER_SECOND`` over every window after the first
(``SendPace``); a stream the same kind of floor counted only over the time
its sends wait for the reader, and no single wait past
``MEETING_MEDIA_STREAM_MAX_BLOCKED_SECONDS`` (``StreamPace``: a player reads
ahead and pauses); both at most ``MEETING_MEDIA_SEND_MAX_SECONDS`` in all. A
reader that reads a few bytes now and then, or stops reading, is cut off
there, and the slot is given back.

A recording that is download only (``meeting_media_access.download_only``:
its probe crashed ffprobe) is never played: the stream route answers 409
``media_download_only`` for every ``GET`` and ``HEAD``, a ``Range`` request
included, and writes no played row; the download route sends it as
``application/octet-stream``, ``attachment``, audited as any download.
"""

from __future__ import annotations

import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import anyio
from sqlalchemy import select

from specivo.core.client_ip import rate_limit_subject
from specivo.core.exceptions import AppError
from specivo.core.http_ranges import Sent, bytes_sent
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.services import acting_principal, audit_address_cap, audit_throttle, meeting_media_limits
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_access import meeting_not_found
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_media_access import download_only_reason, media_file
from specivo.services.meeting_media_pace import SendPace, StreamPace
from specivo.services.meeting_media_types import served_as
from specivo.services.meeting_service import principal_details
from specivo.services.security_audit_service import AuditEvent, current_request_info

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User

_attachments = AttachmentService()

#: ``meeting_media_played``: one row per key and hour; the range requests between are not counted. While
#: Valkey is down each worker keeps the window itself.
PLAYED_POLICY = audit_throttle.Policy(window=3600, count=False, local_fallback=True)
#: ``meeting_media_played`` past the address cap: one key per caller, recording and hour, addresses counted.
SPREAD_POLICY = audit_throttle.Policy(window=3600, count_ttl=6 * 3600)
#: ``meeting_media_downloaded`` for a request answered with byte 0: one row a minute per key, repeats counted
#: (in this process while Valkey is down).
DOWNLOAD_POLICY = audit_throttle.Policy(window=60, local_fallback=True)
#: ``meeting_media_downloaded`` with ``partial`` for any other range: one row an hour per key, repeats counted.
PARTIAL_POLICY = audit_throttle.Policy(window=3600, local_fallback=True)

Disposition = Literal["inline", "attachment"]

#: The type a download-only recording is sent as, so nothing decodes it on the way.
OPAQUE_TYPE = "application/octet-stream"
DOWNLOAD_ONLY_CODE = "media_download_only"


def download_only_refused() -> AppError:
    """The stream route's answer for a recording that is only downloaded (its probe crashed ffprobe)."""
    return AppError(
        code=DOWNLOAD_ONLY_CODE,
        message=download_only_reason(),
        status_code=409,
    )


@dataclass(frozen=True)
class Fetch:
    """What the audit needs of a request for a recording."""

    #: ``HEAD``: no file is sent, nothing is audited.
    head: bool
    #: Its ``Range`` and ``If-Range`` headers, as sent.
    range: str | None = None
    if_range: str | None = None

    def sent(self, file_size: int) -> Sent:
        """Which bytes the answer carries, by the parser that serves them (``core.http_ranges.bytes_sent``)."""
        return bytes_sent(self.range, self.if_range, file_size)


@dataclass(frozen=True)
class ServedFile:
    """A recording file to send: where it is, how it is sent, and which attachment it is."""

    path: Path
    content_type: str
    filename: str
    disposition: Disposition
    attachment_id: int
    size: int
    #: Never inline: only the download route sends it, as :data:`OPAQUE_TYPE`.
    download_only: bool = False
    #: The caller's stream slot, for the response to hold while it sends, and the pace it keeps meanwhile
    #: (None for a ``HEAD``).
    hold: Callable[[], AbstractAsyncContextManager[SendPace | StreamPace]] | None = None


async def stream(
    session: AsyncSession, project_key: str, number: int, user: User, request: Request, fetch: Fetch
) -> ServedFile:
    """The meeting's recording to play, for *user*; 404 when there is none they may play. Audited, throttled."""
    meeting = await _meeting(session, project_key, number, user, request)
    served = await _file(session, user, meeting, download=False)
    if served.download_only:
        raise download_only_refused()
    if fetch.head:
        return served

    async def played() -> None:
        await _audit(session, AuditEvent.MEETING_MEDIA_PLAYED, meeting, user, served.attachment_id, PLAYED_POLICY)

    return await _with_slot(served, user, played, StreamPace)


async def download(
    session: AsyncSession, project_key: str, number: int, user: User, request: Request, fetch: Fetch
) -> ServedFile:
    """The meeting's recording as a download, for *user*; 404 when there is none. Audited once per download."""
    meeting = await _meeting(session, project_key, number, user, request)
    served = await _file(session, user, meeting, download=True)
    if fetch.head:
        return served
    sent = fetch.sent(served.size)

    async def downloaded() -> None:
        if sent == "nothing":
            return
        whole = sent == "from_start"
        await _audit(
            session,
            AuditEvent.MEETING_MEDIA_DOWNLOADED,
            meeting,
            user,
            served.attachment_id,
            DOWNLOAD_POLICY if whole else PARTIAL_POLICY,
            partial=not whole,
        )

    return await _with_slot(served, user, downloaded, SendPace)


async def _with_slot(
    served: ServedFile,
    user: User,
    audit: Callable[[], Awaitable[None]],
    pace: Callable[[], SendPace | StreamPace],
) -> ServedFile:
    """Take the caller's stream slot (429 when full, nothing audited), then write the audit row; the slot to hold.

    The response holds it with the pace it must keep, made by *pace*
    (:class:`StreamPace` for playback, :class:`SendPace` for a download): a
    reader too slow, or still reading after the maximum lifetime, is cut
    off and the slot given back.

    If the row cannot be written the slot is given back at once. Once
    returned, the response holds it; should the response never run (the
    request's commit fails), the slot lapses on its own
    (``meeting_media_limits.UNHELD_SECONDS``).
    """
    lease = await meeting_media_limits.take_stream_slot(user)
    try:
        await audit()
    except BaseException:
        await lease.release()
        raise

    @asynccontextmanager
    async def paced() -> AsyncIterator[SendPace | StreamPace]:
        async with lease.held():
            yield pace()

    return replace(served, hold=paced)


async def _meeting(session: AsyncSession, project_key: str, number: int, user: User, request: Request) -> Meeting:
    _, meeting = await find_meeting(session, project_key, number, user, request=request, audit_reads=True)
    return meeting


async def _file(session: AsyncSession, user: User, meeting: Meeting, *, download: bool) -> ServedFile:
    """The meeting's recording on disk; the meeting's 404 for anything that is not there to serve."""
    attachment_id = meeting.media_attachment_id
    chosen = None if attachment_id is None else await media_file(session, user, meeting, attachment_id)
    if chosen is None:
        raise meeting_not_found()
    attachment = await session.scalar(
        select(Attachment).where(
            Attachment.id == chosen.attachment_id,
            Attachment.container_type == MEETING_CONTAINER,
            Attachment.container_id == meeting.id,
        )
    )
    if attachment is None:
        raise meeting_not_found()
    path = _attachments.stored_path(attachment)
    try:
        found = await anyio.to_thread.run_sync(path.stat)
    except OSError:
        found = None
    if found is None or not stat.S_ISREG(found.st_mode):
        raise meeting_not_found()
    content_type, disposition = _sent_as(attachment, chosen.download_only, download=download)
    return ServedFile(
        path, content_type, attachment.filename, disposition, attachment.id, found.st_size, chosen.download_only
    )


def _sent_as(attachment: Attachment, download_only: bool, *, download: bool) -> tuple[str, Disposition]:
    """The ``Content-Type`` and disposition of the recording: opaque and ``attachment`` when download only."""
    if download_only:
        return OPAQUE_TYPE, "attachment"
    content_type, kind = served_as(MEETING_CONTAINER, attachment.content_type or OPAQUE_TYPE)
    return content_type, "inline" if kind == "inline" and not download else "attachment"


def _details(meeting: Meeting, user: User, attachment_id: int) -> dict[str, Any]:
    principal = acting_principal.principal_for(user.id)
    return {
        "number": meeting.number,
        "attachment_id": attachment_id,
        "api_key_id": principal.api_key_id if principal is not None else None,
        **principal_details(user),
    }


def audit_key(
    event: AuditEvent,
    user_id: int,
    api_key_id: int | None,
    attachment_id: int,
    ip: str | None,
    *,
    partial: bool = False,
) -> str:
    """The throttle key of a recording event: user, API key (``-``: a browser session), file, address group.

    A played or partial key ends with the UTC hour, so its window is the
    clock hour; a download's key does not (its window is a minute).
    """
    subject = rate_limit_subject(ip) if ip else "-"
    key = f"{event}:{user_id}:{api_key_id or '-'}:{attachment_id}:{subject}"
    if event is AuditEvent.MEETING_MEDIA_PLAYED or partial:
        key = f"{key}:{'partial:' if partial else ''}{_hour()}"
    return key


def spread_key(user_id: int, api_key_id: int | None, attachment_id: int) -> str:
    """The key of a caller's played events past the address cap: user, API key, file and UTC hour, no address."""
    return f"{AuditEvent.MEETING_MEDIA_PLAYED}:{user_id}:{api_key_id or '-'}:{attachment_id}:spread:{_hour()}"


def _hour() -> str:
    return utcnow().strftime("%Y%m%d%H")


async def _audit(
    session: AsyncSession,
    event: AuditEvent,
    meeting: Meeting,
    user: User,
    attachment_id: int,
    policy: audit_throttle.Policy,
    *,
    partial: bool = False,
) -> None:
    details = _details(meeting, user, attachment_id)
    if partial:
        details["partial"] = True
    ip = current_request_info()["ip_address"]
    key = audit_key(event, user.id, details["api_key_id"], attachment_id, ip, partial=partial)
    fields: dict[str, Any] = {
        "user_id": user.id,
        "resource_type": "meeting",
        "resource_id": meeting.id,
        "project_id": meeting.project_id,
        "details": details,
    }
    if event is AuditEvent.MEETING_MEDIA_PLAYED:
        spread = spread_key(user.id, details["api_key_id"], attachment_id)
        await audit_address_cap.write_first_addresses(
            session, key, spread, event, policy=policy, spread_policy=SPREAD_POLICY, **fields
        )
        return
    await audit_throttle.write(session, key, event, policy=policy, hold=False, **fields)
