"""Transcripts of meetings: preview, import (replace or append) and the passage list.

The router checks the module, the meeting's visibility (404) and
``manage_meetings`` (403) before anything here runs, and reads the upload
within its size limit. This service does the rest, the same for REST and,
later, MCP and the web pages.

Preview
    Parses the file and returns the report, the speaker labels with their
    counts and the first passages. It stores nothing and does not lock or
    change the meeting.

Import
    The caller has run :func:`specivo.services.transcript_access.authorize`
    (the router does, before it reads the body). The import ends the read
    transaction (no database connection is held while parsing), parses (no lock is held while parsing; see
    :mod:`specivo.services.transcript_parsing` for threads and memory), then
    takes the meeting's row lock, so two imports of one meeting run one after
    the other and never interleave their numbers, and writes everything in
    one savepoint: either the whole transcript is stored or nothing is. The
    complete access check (``transcript_access.recheck``: credentials, project,
    module, visibility, ``manage_meetings``, "on behalf of") runs again under
    the lock from fresh rows, and the acted-for person must still be able to
    open the meeting after the write.

    - ``replace`` removes the meeting's passages first. It is refused with
      409 ``transcript_has_links`` while any passage carries a link, a
      decision or an action item (the checks registered with
      :func:`register_link_check`: passage links,
      :mod:`specivo.services.passage_link_hooks`), unless ``force`` is set,
      which the audit row records; the links go with the passages.
    - ``append`` adds the passages after the last one; a meeting holds at
      most ``TRANSCRIPT_MAX_MEETING_PASSAGES`` (422 ``transcript_too_long``).
    - A meeting with redactions takes an import only with ``force`` (409
      ``transcript_has_redactions``): the file would bring the hidden words
      back (:mod:`specivo.services.transcript_redaction`).
    - ``offset_ms`` is added to every time in both modes (an append of the
      second half of a recording).

    **Numbering rule.** Numbers are never reused within a meeting, not even
    by a replace when nothing linked to the old passages: a number may have
    been quoted where no link records it (an anchor ``meeting:ACME/12#p34``
    pasted into an issue, a search hit, an agent's notes), and a reused number
    would silently point that quote at different words. So every import
    continues ``meetings.passage_sequence``: a first import numbers 1..n, a
    replace of it n+1..2n, an append after deletes continues after the
    highest number ever handed out. Positions (the reading order) restart at
    1 on a replace and continue after the last passage on an append.

    Speaker labels become ``meeting_speakers`` rows, one per distinct label as
    written (case-sensitive) and unmapped; a label the meeting already has
    keeps its row and its mapping. The labels nobody has mapped are then
    matched automatically (``SpeakerService.auto_match``). A replace removes the speakers no passage
    uses any more (also when it replaced no passage). The meeting becomes ``held`` with ``transcript_status``
    ``imported`` (a verified transcript is unverified, with an ``unverify`` row
    and audit event after the import row), its warning counts
    are stored (a replace resets them, an append adds to them), one
    ``passage_revisions`` row of action ``import`` records who imported, and
    on whose behalf, and an audit event ``meeting_transcript_imported`` is
    written (number, mode, counts, ``force`` and how many labels were matched
    automatically; never text or labels).

An agent acting for a person (a service account whose key works for
someone) may preview and import only when that person may manage meetings in
the project and open this meeting (``meeting_access.guard``, part of
``transcript_access``); else 403 ``on_behalf_of_not_permitted``, before the
file is read.

Passage text is plain text and is returned exactly as stored; every renderer
escapes it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy import Select, delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    TRANSCRIPT_ERRORS_SHOWN,
    TRANSCRIPT_INSERT_BATCH,
    TRANSCRIPT_MAX_MEETING_PASSAGES,
    TRANSCRIPT_MAX_TIME_MS,
    TRANSCRIPT_PREVIEW_PASSAGES,
)
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import (
    STATUS_HELD,
    TRANSCRIPT_IMPORTED,
    TRANSCRIPT_VERIFIED,
    VISIBILITY_PARTICIPANTS,
    ExternalParticipant,
    Meeting,
)
from specivo.models.passage import ACTION_IMPORT, MeetingSpeaker, Passage, normalize_label
from specivo.models.user import User
from specivo.schemas.transcript import (
    ImportMode,
    ParsedPassageOut,
    ParseIssueOut,
    PassageOut,
    SpeakerCountOut,
    TranscriptImportOut,
    TranscriptPreviewOut,
)
from specivo.services import (
    domain_events,
    passage_hooks,
    passage_revisions,
    transcript_access,
    transcript_parsing,
    transcript_redaction,
)
from specivo.services.external_participant_service import ExternalParticipantService
from specivo.services.meeting_access import lock_meeting, person_sees
from specivo.services.meeting_service import principal_details
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.speaker_service import SpeakerService, speaker_names
from specivo.services.transcripts import ParsedPassage, ParseIssue, ParseResult

MODE_REPLACE: ImportMode = "replace"
MODE_APPEND: ImportMode = "append"
CODE_INVALID = "transcript_invalid"
CODE_HAS_LINKS = "transcript_has_links"
CODE_TOO_LONG = "transcript_too_long"
CODE_HAS_REDACTIONS = "transcript_has_redactions"

#: A check whether any passage of a meeting carries a link, a decision or an action item.
LinkCheck = Callable[[AsyncSession, int], Awaitable[bool]]
_link_checks: list[LinkCheck] = []

_audit = SecurityAuditService()
_speakers = SpeakerService()


def register_link_check(check: LinkCheck) -> None:
    """Make a replace without ``force`` refuse while *check* finds something linked to the meeting's passages.

    The passage link, decision and action item services register theirs; until
    they exist nothing is linked and a replace always goes ahead.
    """
    if check not in _link_checks:
        _link_checks.append(check)


async def transcript_has_links(session: AsyncSession, meeting_id: int) -> bool:
    """Whether any registered check finds a link, decision or action item on the meeting's passages."""
    for check in _link_checks:
        if await check(session, meeting_id):
            return True
    return False


@dataclass(frozen=True, slots=True)
class TranscriptUpload:
    """A transcript file and how to import it."""

    content: bytes
    filename: str | None = None
    format: str | None = None
    mode: ImportMode = MODE_REPLACE
    offset_ms: int = 0
    force: bool = False


@dataclass(frozen=True, slots=True)
class PassageFilters:
    """Filters of the passage list: a speaker label, a starting passage, words in the text, given numbers."""

    speaker: str | None = None
    from_number: int | None = None
    q: str | None = None
    numbers: tuple[int, ...] | None = None


async def release_connection(session: AsyncSession) -> None:
    """End the read transaction so no pooled connection is held while a file is read or parsed.

    Sessions keep their objects loaded across a commit (``expire_on_commit``
    is off); the import reloads the meeting under its row lock afterwards.
    """
    await session.commit()


def _issue_out(issue: ParseIssue) -> ParseIssueOut:
    return ParseIssueOut(line=issue.line, code=issue.code, message=issue.message, path=issue.path)


def _invalid(result: ParseResult) -> AppError:
    """422 ``transcript_invalid`` with the first errors, their codes unchanged."""
    return AppError(
        code=CODE_INVALID,
        message=_("The transcript cannot be imported."),
        status_code=422,
        details={
            "format": result.format,
            "errors": [e.to_dict() for e in result.errors[:TRANSCRIPT_ERRORS_SHOWN]],
            # Counted among the errors the parser reports, which stop at TRANSCRIPT_MAX_REPORTED_ISSUES.
            "error_count": len(result.errors),
        },
    )


async def _parse(upload: TranscriptUpload) -> ParseResult:
    result = await transcript_parsing.parse(upload.content, upload.filename, upload.format)
    if not result.ok:
        raise _invalid(result)
    return result


def _shift(value: int | None, offset_ms: int) -> int | None:
    return None if value is None else value + offset_ms


def _check_offset(passages: Sequence[ParsedPassage], offset_ms: int) -> None:
    if offset_ms == 0:
        return
    latest = max((t for p in passages for t in (p.start_ms, p.end_ms) if t is not None), default=0)
    if latest + offset_ms > TRANSCRIPT_MAX_TIME_MS:
        raise ValidationError(
            _("The offset moves passage times past the largest time a passage can have."), field="offset_ms"
        )


def _merged_counts(old: dict[str, int] | None, new: dict[str, int]) -> dict[str, int]:
    merged = Counter(old or {})
    merged.update(new)
    return dict(merged)


def _passage_out(passage: Passage, label: str | None, name: str | None) -> PassageOut:
    return PassageOut(
        number=passage.number,
        position=passage.position,
        speaker=label,
        speaker_name=name,
        speaker_id=passage.speaker_id,
        start_ms=passage.start_ms,
        end_ms=passage.end_ms,
        text=passage.text,
        lock_version=passage.lock_version,
        created_at=passage.created_at,
        updated_at=passage.updated_at,
    )


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class TranscriptService:
    """See the module docstring."""

    async def _check_room(self, session: AsyncSession, meeting: Meeting, upload: TranscriptUpload, adding: int) -> None:
        if upload.mode != MODE_APPEND:
            return
        if await self.count(session, meeting) + adding > TRANSCRIPT_MAX_MEETING_PASSAGES:
            raise AppError(
                code=CODE_TOO_LONG,
                message=_("A meeting holds at most %(count)d passages.") % {"count": TRANSCRIPT_MAX_MEETING_PASSAGES},
                status_code=422,
            )

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    async def preview(self, session: AsyncSession, upload: TranscriptUpload) -> TranscriptPreviewOut:
        """The parse report of *upload*; stores nothing. 422 ``transcript_invalid`` for a fatal error.

        The caller ran ``transcript_access.authorize`` for the meeting first.
        """
        await release_connection(session)
        result = await _parse(upload)
        _check_offset(result.passages, upload.offset_ms)
        return TranscriptPreviewOut(
            format=result.format,
            passage_count=len(result.passages),
            speakers=[SpeakerCountOut(label=s.label, count=s.count) for s in result.speakers],
            passages=[
                ParsedPassageOut(
                    **{
                        **p.to_dict(),
                        "start_ms": _shift(p.start_ms, upload.offset_ms),
                        "end_ms": _shift(p.end_ms, upload.offset_ms),
                    }
                )
                for p in result.passages[:TRANSCRIPT_PREVIEW_PASSAGES]
            ],
            warnings=[_issue_out(w) for w in result.warnings],
            warning_counts=dict(result.warning_counts),
        )

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    async def import_(
        self,
        session: AsyncSession,
        meeting: Meeting,
        actor: User,
        upload: TranscriptUpload,
        request: Request | None = None,
    ) -> TranscriptImportOut:
        """Store *upload* as the meeting's transcript (``replace``) or after it (``append``); see the module.

        The caller ran ``transcript_access.authorize``; the whole check runs again
        here under the meeting's row lock, after the parse, before any write.
        """
        await release_connection(session)
        result = await _parse(upload)
        _check_offset(result.passages, upload.offset_ms)
        await lock_meeting(session, meeting)  # 404 when the meeting was deleted meanwhile
        meeting = await transcript_access.recheck(session, meeting.project_id, meeting.number, actor, request)
        if not upload.force and await transcript_redaction.has_redactions(session, meeting.id):
            raise AppError(
                code=CODE_HAS_REDACTIONS,
                message=_("Parts of this transcript were redacted; import with force to bring the file's text in."),
                status_code=409,
            )
        async with session.begin_nested():
            replaced = await self._clear(session, meeting, upload)
            await self._check_room(session, meeting, upload, len(result.passages))
            verified = meeting.transcript_status == TRANSCRIPT_VERIFIED
            first_number = await self._store(session, meeting, result, upload)
            auto_mapped = await _speakers.auto_match(session, meeting, actor)
            await self._record(session, meeting, actor, result, upload, replaced, first_number)
            if verified:
                await passage_revisions.set_unverified(
                    session, meeting, actor, passage_revisions.REASON_EDITED, after=ACTION_IMPORT
                )
            await passage_hooks.imported(session, meeting.id)
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, meeting)
        await self._log(session, meeting, actor, result, upload, replaced, auto_mapped)
        await domain_events.transcript_imported(session, meeting, actor)
        return TranscriptImportOut(
            mode=upload.mode,
            format=result.format,
            imported=len(result.passages),
            replaced=replaced,
            first_number=first_number,
            last_number=first_number + len(result.passages) - 1,
            passage_count=await self.count(session, meeting),
            speakers=await self.speaker_counts(session, meeting),
            warnings=[_issue_out(w) for w in result.warnings],
            warning_counts=dict(result.warning_counts),
            transcript_status=meeting.transcript_status,
            meeting_lock_version=meeting.lock_version,
        )

    async def _clear(self, session: AsyncSession, meeting: Meeting, upload: TranscriptUpload) -> int:
        """For a replace: refuse while passages carry links (unless forced), then delete them; their count."""
        if upload.mode != MODE_REPLACE:
            return 0
        existing = await self.count(session, meeting)
        if existing == 0:
            return 0
        if not upload.force and await transcript_has_links(session, meeting.id):
            raise AppError(
                code=CODE_HAS_LINKS,
                message=_("Passages of this transcript are linked; replace it with force to remove them anyway."),
                status_code=409,
            )
        await session.execute(delete(Passage).where(Passage.meeting_id == meeting.id))
        return existing

    async def _store(
        self,
        session: AsyncSession,
        meeting: Meeting,
        result: ParseResult,
        upload: TranscriptUpload,
    ) -> int:
        """Insert the speakers and passages and move the meeting on; the first new passage number."""
        speakers = await self._speaker_ids(session, meeting, (s.label for s in result.speakers))
        start_position = 0 if upload.mode == MODE_REPLACE else await self._last_position(session, meeting)
        first_number = meeting.passage_sequence + 1
        rows = [
            {
                "meeting_id": meeting.id,
                "project_id": meeting.project_id,
                "number": first_number + index,
                "position": start_position + index + 1,
                "speaker_id": speakers.get(p.speaker) if p.speaker is not None else None,
                "start_ms": _shift(p.start_ms, upload.offset_ms),
                "end_ms": _shift(p.end_ms, upload.offset_ms),
                "text": p.text,
                "lock_version": 1,
            }
            for index, p in enumerate(result.passages)
        ]
        for begin in range(0, len(rows), TRANSCRIPT_INSERT_BATCH):
            await session.execute(insert(Passage).values(rows[begin : begin + TRANSCRIPT_INSERT_BATCH]))
        if upload.mode == MODE_REPLACE:
            await self._drop_unused_speakers(session, meeting)
        meeting.passage_sequence = first_number + len(rows) - 1
        meeting.transcript_status = TRANSCRIPT_IMPORTED
        meeting.status = STATUS_HELD
        meeting.verified_by_id = None
        meeting.verified_at = None
        counts = dict(result.warning_counts)
        meeting.transcript_warning_counts = (
            counts if upload.mode == MODE_REPLACE else _merged_counts(meeting.transcript_warning_counts, counts)
        )
        await session.flush()
        return first_number

    async def _speaker_ids(self, session: AsyncSession, meeting: Meeting, labels: Iterable[str]) -> dict[str, int]:
        """The speaker id of every label, creating unmapped rows for the labels the meeting does not have."""
        known = await self._speakers_by_label(session, meeting)
        new = [label for label in dict.fromkeys(labels) if label not in known]
        rows = [{"meeting_id": meeting.id, "label": label, "label_normalized": normalize_label(label)} for label in new]
        for begin in range(0, len(rows), TRANSCRIPT_INSERT_BATCH):
            await session.execute(insert(MeetingSpeaker).values(rows[begin : begin + TRANSCRIPT_INSERT_BATCH]))
        return await self._speakers_by_label(session, meeting) if new else known

    async def _speakers_by_label(self, session: AsyncSession, meeting: Meeting) -> dict[str, int]:
        rows = await session.execute(
            select(MeetingSpeaker.label, MeetingSpeaker.id).where(MeetingSpeaker.meeting_id == meeting.id)
        )
        return {label: speaker_id for label, speaker_id in rows.all()}

    async def _drop_unused_speakers(self, session: AsyncSession, meeting: Meeting) -> None:
        """Delete the speakers no passage uses; external people only they named in a restricted meeting go too."""
        used = select(Passage.id).where(Passage.speaker_id == MeetingSpeaker.id).exists()
        dropped = await session.execute(
            delete(MeetingSpeaker)
            .where(MeetingSpeaker.meeting_id == meeting.id, ~used)
            .returning(MeetingSpeaker.external_participant_id)
        )
        externals = [eid for eid in dropped.scalars() if eid is not None]
        if externals and meeting.visibility == VISIBILITY_PARTICIPANTS:
            await ExternalParticipantService().prune_orphans(session, meeting.project_id, externals)

    async def _last_position(self, session: AsyncSession, meeting: Meeting) -> int:
        last = await session.scalar(select(func.max(Passage.position)).where(Passage.meeting_id == meeting.id))
        return int(last or 0)

    async def _record(
        self,
        session: AsyncSession,
        meeting: Meeting,
        actor: User,
        result: ParseResult,
        upload: TranscriptUpload,
        replaced: int,
        first_number: int,
    ) -> None:
        """The ``passage_revisions`` row of the import, with the acting principal."""
        passage_revisions.record(
            session,
            meeting,
            actor,
            ACTION_IMPORT,
            details={
                **_import_details(result, upload, replaced),
                "first_number": first_number,
                "last_number": first_number + len(result.passages) - 1,
                "warning_counts": dict(result.warning_counts),
            },
        )
        await session.flush()

    async def _log(
        self,
        session: AsyncSession,
        meeting: Meeting,
        actor: User,
        result: ParseResult,
        upload: TranscriptUpload,
        replaced: int,
        auto_mapped: int,
    ) -> None:
        details: dict[str, Any] = {
            "number": meeting.number,
            **_import_details(result, upload, replaced),
            "auto_mapped": auto_mapped,
        }
        details.update(principal_details(actor))
        await _audit.log_event(
            session,
            AuditEvent.MEETING_TRANSCRIPT_IMPORTED,
            user_id=actor.id,
            resource_type="meeting",
            resource_id=meeting.id,
            project_id=meeting.project_id,
            details=details,
        )

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def count(self, session: AsyncSession, meeting: Meeting) -> int:
        """How many passages the meeting has."""
        return int(await session.scalar(select(func.count(Passage.id)).where(Passage.meeting_id == meeting.id)) or 0)

    async def speaker_counts(self, session: AsyncSession, meeting: Meeting) -> list[SpeakerCountOut]:
        """The meeting's speaker labels with their passage counts, in order of first appearance."""
        stmt = (
            select(MeetingSpeaker.label, func.count(Passage.id))
            .join(Passage, Passage.speaker_id == MeetingSpeaker.id)
            .where(MeetingSpeaker.meeting_id == meeting.id)
            .group_by(MeetingSpeaker.id, MeetingSpeaker.label)
            .order_by(func.min(Passage.position), MeetingSpeaker.id)
        )
        return [SpeakerCountOut(label=label, count=int(count)) for label, count in (await session.execute(stmt)).all()]

    async def list_passages(
        self,
        session: AsyncSession,
        meeting: Meeting,
        reader: User,
        filters: PassageFilters,
        offset: int,
        limit: int,
    ) -> tuple[list[PassageOut], int]:
        """A page of the meeting's passages in reading order, and how many match. The caller checked visibility.

        ``speaker`` is the label as written; ``speaker_name`` the name *reader*
        sees for it through the mapping (``speaker_service.speaker_names``).
        """
        stmt = await self._filtered(session, meeting, filters)
        total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = (
            await session.execute(stmt.order_by(Passage.position, Passage.number).offset(offset).limit(limit))
        ).all()
        names = await speaker_names(
            session,
            reader,
            {(p.speaker_id, label, uid, ext) for p, label, uid, ext in rows if p.speaker_id and label is not None},
        )
        return [
            _passage_out(passage, label, names.get(passage.speaker_id) if passage.speaker_id else None)
            for passage, label, _uid, _ext in rows
        ], total

    async def _filtered(
        self, session: AsyncSession, meeting: Meeting, filters: PassageFilters
    ) -> Select[Passage, str | None, int | None, str | None]:
        stmt = (
            select(Passage, MeetingSpeaker.label, MeetingSpeaker.user_id, ExternalParticipant.name)
            .outerjoin(MeetingSpeaker, MeetingSpeaker.id == Passage.speaker_id)
            .outerjoin(ExternalParticipant, ExternalParticipant.id == MeetingSpeaker.external_participant_id)
            .where(Passage.meeting_id == meeting.id)
        )
        if filters.numbers is not None:
            stmt = stmt.where(Passage.number.in_(filters.numbers))
        if filters.speaker is not None:
            stmt = stmt.where(MeetingSpeaker.label == filters.speaker)
        if filters.q:
            stmt = stmt.where(Passage.text.ilike(f"%{_escape_like(filters.q)}%", escape="\\"))
        if filters.from_number is not None:
            start = await session.scalar(
                select(Passage.position).where(Passage.meeting_id == meeting.id, Passage.number == filters.from_number)
            )
            if start is None:
                raise ValidationError(_("The meeting has no passage with this number"), field="from_number")
            stmt = stmt.where(Passage.position >= start)
        return stmt


def _import_details(result: ParseResult, upload: TranscriptUpload, replaced: int) -> dict[str, Any]:
    """Mode, format, counts and flags of an import: what the revision row and the audit row both record."""
    return {
        "mode": upload.mode,
        "format": result.format,
        "imported": len(result.passages),
        "replaced": replaced,
        "offset_ms": upload.offset_ms,
        "force": upload.force,
    }


# Passage links register their link check and hooks on import; imported last, as it registers with this module.
from specivo.services import passage_link_hooks  # noqa: E402, F401
