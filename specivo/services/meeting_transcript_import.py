"""The import dialog of a meeting page: preview a transcript, then import it.

Both steps go through the services the REST routes use
(``TranscriptService.preview`` and ``import_``), after the same access check
(``transcript_access.authorize``, run by the page before the body is read):

- :meth:`TranscriptImportPages.preview` parses the upload and reports what an
  import would store: the format, the counts, the warnings grouped by code
  with their lines, the first passages, and the speakers found with the
  person each would be (``SpeakerService.propose``). It also says whether
  the meeting has a transcript to replace and whether its passages carry
  links, so the dialog can ask before a replace removes them. **Nothing is
  stored**: the preview only reads. The dialog asks for each consequence on
  its own (a checkbox each) and sends ``force_links`` and ``force_redactions``
  only for what the person confirmed.
- :meth:`TranscriptImportPages.import_` imports it. A refusal the person can
  act on comes back as an :class:`ImportPreview` with what to show (the
  fatal errors with their lines, the consequences still to confirm, a size
  or field error); a refusal of access (403, 404) is raised, except
  ``transcript_redactions_forbidden``: the meeting has redactions and only
  an instance administrator in a browser may import over them (the
  service's check), which the dialog says instead of offering Import. The
  preview says it up front (``redactions_forbidden``). The same goes for
  ``transcript_purged_redactions``: a redaction of the meeting was purged, so
  nobody may import, administrators included (``redactions_purged``, which
  the dialog names instead).

Parser codes stay codes here; the templates name them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.conversations.schemas.transcript import ParseIssueOut
from specivo.core.exceptions import AppError

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.schemas.speaker import SpeakerProposalOut
    from specivo.conversations.schemas.transcript import TranscriptImportOut, TranscriptPreviewOut
    from specivo.models.meeting import Meeting
    from specivo.models.user import User

#: Speakers of a preview shown with their proposed match (a transcript may name thousands).
PREVIEW_SPEAKERS = 200
#: Lines listed under one warning code; the rest are counted.
LINES_PER_WARNING = 12

CODE_HAS_LINKS = "transcript_has_links"
CODE_HAS_REDACTIONS = "transcript_has_redactions"
CODE_NEEDS_CONFIRMATION = "transcript_needs_confirmation"
CODE_REDACTIONS_FORBIDDEN = conversations.CODE_REDACTIONS_FORBIDDEN
CODE_PURGED_REDACTIONS = conversations.CODE_PURGED_REDACTIONS
#: The consequence each refusal code is about, as the dialog names them.
_CONFIRMATION_CODES = {CODE_HAS_LINKS: "links", CODE_HAS_REDACTIONS: "redactions"}
CODE_INVALID = "transcript_invalid"

_transcripts = conversations.TranscriptService()
_speakers = conversations.SpeakerService()


@dataclass(frozen=True, slots=True)
class WarningGroup:
    """The warnings of one code: how many there are, and where (``Line 12`` or a JSON path) for the first ones."""

    code: str
    count: int
    issues: list[ParseIssueOut]

    @property
    def more(self) -> int:
        return max(self.count - len(self.issues), 0)


@dataclass(slots=True)
class ImportPreview:
    """What the dialog shows after Preview, or after an import it refused.

    ``report`` is None when the transcript cannot be imported: then
    ``errors`` (fatal, with lines) or ``problem`` (a message, with the
    ``problem_field`` it is about) say why. ``force_needed`` lists, after an
    import was refused, the consequences the person has not confirmed yet:
    ``links`` (a replace would remove passages that carry links) and
    ``redactions`` (parts of the transcript were redacted).
    ``redactions_forbidden``: the transcript has redactions and the person
    may not import over them (not an instance administrator in a browser).
    ``redactions_purged``: a redaction was purged, so nobody may import
    (``redactions_forbidden`` is then set too).
    """

    report: TranscriptPreviewOut | None = None
    errors: list[ParseIssueOut] = field(default_factory=list)
    error_count: int = 0
    problem: str = ""
    problem_field: str = ""
    speakers: list[SpeakerProposalOut] = field(default_factory=list)
    groups: list[WarningGroup] = field(default_factory=list)
    existing: int = 0
    has_links: bool = False
    has_redactions: bool = False
    redactions_forbidden: bool = False
    redactions_purged: bool = False
    force_needed: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ImportDone:
    """An import that was stored, and how many labels it left unmapped."""

    result: TranscriptImportOut
    unmapped: int


def group_warnings(report: TranscriptPreviewOut) -> list[WarningGroup]:
    """The warnings by code in order of first appearance, with their count from ``warning_counts``."""
    issues: dict[str, list[ParseIssueOut]] = {}
    for warning in report.warnings:
        issues.setdefault(warning.code, []).append(warning)
    for code in report.warning_counts:
        issues.setdefault(code, [])
    return [
        WarningGroup(code, max(report.warning_counts.get(code, 0), len(found)), found[:LINES_PER_WARNING])
        for code, found in issues.items()
    ]


def unconfirmed(exc: AppError) -> list[str]:
    """The consequences a 409 of the import names as unconfirmed (``links``, ``redactions``); [] for another error."""
    if exc.code not in (CODE_HAS_LINKS, CODE_HAS_REDACTIONS, CODE_NEEDS_CONFIRMATION):
        return []
    details: dict[str, Any] = exc.details if isinstance(exc.details, dict) else {}
    codes = [c.get("code") for c in details.get("confirmations", []) if isinstance(c, dict)] or [exc.code]
    return [_CONFIRMATION_CODES[code] for code in codes if code in _CONFIRMATION_CODES]


def _refusal(exc: AppError) -> ImportPreview:
    """What the dialog shows for a refusal the person can act on; re-raises a refusal of access."""
    if exc.status_code in (401, 403, 404):
        raise exc
    details: dict[str, Any] = exc.details if isinstance(exc.details, dict) else {}
    if exc.code == CODE_INVALID:
        errors = [ParseIssueOut.model_validate(e) for e in details.get("errors", [])]
        return ImportPreview(errors=errors, error_count=int(details.get("error_count") or len(errors)))
    return ImportPreview(problem=exc.message, problem_field=exc.field or "")


class TranscriptImportPages:
    """See the module docstring."""

    async def preview(
        self, session: AsyncSession, meeting: Meeting, actor: User, upload: conversations.TranscriptUpload
    ) -> ImportPreview:
        """The report of *upload* for *meeting*; stores nothing. The caller ran ``transcript_access.authorize``."""
        conversation = await conversations.get(session, meeting.conversation_id)
        try:
            report = await _transcripts.preview(session, upload, conversation=conversation)
        except AppError as exc:
            return _refusal(exc)
        labels = [(s.label, s.count) for s in report.speakers[:PREVIEW_SPEAKERS]]
        existing = await _transcripts.count(session, conversation)
        # Redactions outlive the passages they hid (they hang off the history), so no passage count here.
        # A purged one is never undone, and an erased person's words are gone the same way.
        purged = await conversations.has_purged_redactions(session, conversation.id)
        redacted = purged or await conversations.has_redactions(session, conversation.id)
        return ImportPreview(
            report=report,
            speakers=await _speakers.propose(session, conversation, actor, labels),
            groups=group_warnings(report),
            existing=existing,
            has_links=existing > 0 and await conversations.transcript_has_links(session, conversation.id),
            # Any import of a redacted transcript brings the file's text back: said before Import, not after.
            has_redactions=redacted,
            redactions_forbidden=purged or (redacted and not conversations.can_undo_redaction(actor)),
            redactions_purged=purged,
        )

    async def import_(
        self,
        session: AsyncSession,
        meeting: Meeting,
        actor: User,
        upload: conversations.TranscriptUpload,
        request: Request | None = None,
    ) -> ImportDone | ImportPreview:
        """Import *upload*; a refusal the person can act on comes back as the preview to show again."""
        conversation = await conversations.get(session, meeting.conversation_id)
        try:
            # The import writes in its own savepoint and ends the read transaction itself (no outer one here).
            result = await _transcripts.import_(session, conversation, actor, upload, request)
        except AppError as exc:
            if exc.code in (CODE_REDACTIONS_FORBIDDEN, CODE_PURGED_REDACTIONS):
                again = await self.preview(session, meeting, actor, upload)
                again.has_redactions = again.redactions_forbidden = True
                again.redactions_purged = again.redactions_purged or exc.code == CODE_PURGED_REDACTIONS
                return again
            needed = unconfirmed(exc)
            if needed:
                again = await self.preview(session, meeting, actor, upload)
                again.has_links = again.has_links or "links" in needed
                again.has_redactions = again.has_redactions or "redactions" in needed
                again.redactions_forbidden = again.redactions_purged or (
                    again.has_redactions and not conversations.can_undo_redaction(actor)
                )
                again.force_needed = needed
                return again
            return _refusal(exc)
        speakers, _total = await _speakers.list_for_reader(session, conversation, actor)
        unmapped = sum(1 for s in speakers if s.passage_count and s.mapped_by is None)
        return ImportDone(result, unmapped)
