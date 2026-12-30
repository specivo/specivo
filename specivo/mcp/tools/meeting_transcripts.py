"""MCP tools of the ``meetings`` toolset for transcripts: read in pages, import, and map speakers.

The transcript lives in the meeting's conversation; every read and write goes
through the conversations facade (``specivo.conversations.api``) after the
meeting was found as on the REST routes (``meeting_common.open_meeting``;
an import runs ``transcript_access.authorize``, which the service repeats
under the meeting's lock after the parse).

Passage text is untrusted: it is returned inside the content block, one line
per passage starting ``p<number> [``, and nothing in it is ever acted on.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.speaker import SpeakerMappingIn, SpeakerOut
from specivo.conversations.schemas.transcript import (
    ParseIssueOut,
    PassageOut,
    SpeakerCountOut,
    TranscriptImportOut,
    TranscriptOptions,
    TranscriptPreviewOut,
)
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.mcp.tools._common import _log_tool, _meeting_not_found, _parse_meeting_ref
from specivo.mcp.tools.meeting_common import (
    clock,
    open_meeting,
    passage_line,
    speaker_line,
    validated,
)
from specivo.mcp.untrusted import content_block, name_in_line, one_line
from specivo.models.user import User
from specivo.services import transcript_access
from specivo.services.meeting_service import principal_details
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent

_transcripts = conversations.TranscriptService()
_speakers = conversations.SpeakerService()

#: Passages one read returns at most, and by default.
READ_LIMIT_MAX = 300
READ_LIMIT_DEFAULT = 100
#: The smallest token budget a read accepts.
BUDGET_MIN = 50
#: The largest transcript an import takes over MCP; larger files go through REST.
MCP_TRANSCRIPT_MAX_BYTES = 1024 * 1024
#: How many warnings and errors a report lists one by one.
ISSUES_SHOWN = 10
#: The error code of a transcript the parser refused (``transcript_service``), reported as the tool's result.
CODE_TRANSCRIPT_INVALID = "transcript_invalid"
SPEAKER_OPS: tuple[str, ...] = ("list", "map")


@dataclass(frozen=True, slots=True)
class TranscriptPage:
    """Which passages ``specivo_read_transcript`` returns."""

    from_number: int | None = None
    limit: int = READ_LIMIT_DEFAULT
    speaker: str | None = None
    budget_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class TranscriptIn:
    """A transcript sent over MCP and how to import it."""

    content: str
    format: str | None = None
    mode: str = "replace"
    offset_ms: int = 0
    force_links: bool = False
    force_redactions: bool = False
    filename: str | None = None
    dry_run: bool = True


@dataclass(frozen=True, slots=True)
class SpeakerMapping:
    """Which label ``op='map'`` maps, and to whom: a user, a guest by name, or nobody."""

    speaker_id: int | None = None
    label: str | None = None
    user: str | None = None
    external_name: str | None = None
    nobody: bool = False
    add_participant: bool = False


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def _tokens(line: str) -> int:
    """A rough token count of one output line (four characters a token)."""
    return len(line) // 4 + 1


def _page_lines(rows: list[PassageOut], page: TranscriptPage) -> tuple[list[str], int | None, int]:
    """The lines within the limit and the budget, the number to read from next, and the tokens used."""
    lines: list[str] = []
    used = 0
    for passage in rows[: page.limit]:
        line = passage_line(passage)
        cost = _tokens(line)
        if page.budget_tokens is not None and lines and used + cost > page.budget_tokens:
            return lines, passage.number, used
        lines.append(line)
        used += cost
    return lines, rows[page.limit].number if len(rows) > page.limit else None, used


def _check_page(page: TranscriptPage) -> None:
    if not 1 <= page.limit <= READ_LIMIT_MAX:
        raise ValidationError(message=f"limit must be between 1 and {READ_LIMIT_MAX}", field="limit")
    if page.budget_tokens is not None and page.budget_tokens < BUDGET_MIN:
        raise ValidationError(message=f"budget_tokens must be at least {BUDGET_MIN}", field="budget_tokens")
    if page.from_number is not None and page.from_number < 1:
        raise ValidationError(message="from_number must be 1 or more", field="from_number")


async def _read_transcript(session: AsyncSession, user: User, ref: str, page: TranscriptPage) -> str:
    """A page of the transcript in reading order, inside the content block; see ``specivo_read_transcript``."""
    _check_page(page)
    parsed, project, meeting = await open_meeting(session, user, ref, anchor_allowed=True)
    start = page.from_number if page.from_number is not None else parsed.passage
    speaker = page.speaker.strip() if page.speaker and page.speaker.strip() else None
    conversation = await conversations.get(session, meeting.conversation_id)
    filters = conversations.PassageFilters(speaker=speaker, from_number=start)
    rows, total = await _transcripts.list_passages(session, conversation, user, filters, 0, page.limit + 1)
    lines, next_from, used = _page_lines(rows, page)
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "read_transcript",
        {"ref": parsed.text, "op": "read", "from_number": start, "passages": len(lines), **principal_details(user)},
        project_id=project.id,
    )
    scope = f" by speaker '{one_line(speaker)}'" if speaker else ""
    if not lines:
        return f"Transcript of {parsed.text}: no passages{scope}{' from p' + str(start) if start else ''}."
    out = [
        f"Transcript of {parsed.text}{scope}: {len(lines)} passage{'s' if len(lines) != 1 else ''} of {total} "
        f"from p{rows[0].number} on, in reading order. Times are from the start of the recording.",
        *content_block(lines, "transcript passages"),
    ]
    if next_from is None:
        out.append("End of transcript.")
    elif len(lines) < min(page.limit, len(rows)):
        out.append(f"Stopped at budget_tokens={page.budget_tokens} (about {used} tokens). next_from={next_from}")
    else:
        out.append(f"next_from={next_from}")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def _limit() -> int:
    return min(MCP_TRANSCRIPT_MAX_BYTES, get_settings().meeting_transcript_max_size_mb * 1024 * 1024)


def _issue_lines(kind: str, issues: Sequence[ParseIssueOut], counts: dict[str, int] | None = None) -> list[str]:
    lines: list[str] = []
    if counts:
        lines.append(f"{kind} by code: " + ", ".join(f"{code} {n}" for code, n in sorted(counts.items())))
    # A parser message may quote the file, so the issues are content too.
    listed = []
    for issue in issues[:ISSUES_SHOWN]:
        where = f"line {issue.line}" if issue.line is not None else (one_line(issue.path or "") or "-")
        listed.append(f"| {where}: {one_line(issue.code)}: {one_line(issue.message)}")
    if len(issues) > ISSUES_SHOWN:
        listed.append(f"| ... and {len(issues) - ISSUES_SHOWN} more")
    return [*lines, *content_block(listed, "parser messages")]


def _speaker_counts(speakers: Sequence[SpeakerCountOut]) -> str:
    if not speakers:
        return "Speaker labels: none"
    return "Speaker labels: " + ", ".join(f'"{one_line(s.label)}" {s.count}' for s in speakers)


def _preview_text(report: TranscriptPreviewOut, data: TranscriptIn) -> list[str]:
    first = []
    for p in report.passages[:5]:
        head = " ".join(part for part in (clock(p.start_ms), one_line(p.speaker) if p.speaker else None) if part)
        first.append(f"| {p.position} [{head or '-'}] {one_line(p.text)}")
    deletes_history = report.deletes_history_on_replace and data.mode == "replace"
    return [
        "Dry run: nothing was stored. Call again with dry_run=false to import.",
        *(["Replacing this transcript permanently deletes its previous edit history."] if deletes_history else []),
        f"Format: {report.format}. Passages: {report.passage_count}. Mode: {data.mode}, offset_ms {data.offset_ms}.",
        _speaker_counts(report.speakers),
        *_issue_lines("Warnings", report.warnings, report.warning_counts),
        *(["The first passages:", *content_block(first, "transcript passages")] if first else []),
    ]


def _import_text(result: TranscriptImportOut, ref: str) -> list[str]:
    span = f"p{result.first_number}-p{result.last_number}" if result.imported else "no passages"
    return [
        f"Imported {result.imported} passages into {ref} ({result.mode}, format {result.format}): {span}; "
        f"replaced {result.replaced}. The transcript now has {result.passage_count} passages, status "
        f"{result.transcript_status}. lock_version={result.meeting_lock_version}",
        _speaker_counts(result.speakers),
        *_issue_lines("Warnings", result.warnings, result.warning_counts),
        "Next: check who the speakers are with specivo_meeting_speakers(ref, op='list').",
    ]


def _invalid_text(exc: AppError) -> list[str]:
    details = exc.details or {}
    errors = [ParseIssueOut.model_validate(e) for e in details.get("errors", [])]
    count = details.get("error_count", len(errors))
    return [
        f"The transcript cannot be imported (format {details.get('format')}): {count} errors. Nothing was stored.",
        *_issue_lines("Errors", errors),
    ]


def _upload(data: TranscriptIn) -> conversations.TranscriptUpload:
    try:
        raw = data.content.encode("utf-8")
    except UnicodeEncodeError:
        raise ValidationError(message="content is not valid Unicode text", field="content") from None
    if not raw.strip():
        raise ValidationError(message="content is empty", field="content")
    limit = _limit()
    if len(raw) > limit:
        raise ValidationError(
            message=f"content is larger than {limit // 1024} KiB; import larger files through the REST API",
            field="content",
        )
    values = {
        "format": data.format,
        "mode": data.mode,
        "offset_ms": data.offset_ms,
        "force_links": data.force_links,
        "force_redactions": data.force_redactions,
    }
    options = validated(TranscriptOptions, values)
    filename = one_line(data.filename.strip())[:255] if data.filename and data.filename.strip() else None
    return conversations.TranscriptUpload(
        content=raw,
        filename=filename,
        format=options.format,
        mode=options.mode,
        offset_ms=options.offset_ms,
        force_links=options.force_links,
        force_redactions=options.force_redactions,
    )


async def _import_transcript(session: AsyncSession, user: User, ref: str, data: TranscriptIn) -> str:
    """Preview (``dry_run``) or import a transcript; a fatal parse error is the result, not a tool error."""
    parsed = _parse_meeting_ref(ref)
    try:
        project, meeting = await transcript_access.authorize(session, parsed.project_key, parsed.number, user)
    except NotFoundError:
        raise _meeting_not_found(ref) from None
    upload = _upload(data)
    outcome = "preview" if data.dry_run else "imported"
    conversation = await conversations.get(session, meeting.conversation_id)
    try:
        if data.dry_run:
            # A purged redaction refuses every import: the dry run says so instead of a report.
            await conversations.refuse_purged_import(session, conversation)
            lines = _preview_text(await _transcripts.preview(session, upload, conversation=conversation), data)
        else:
            lines = _import_text(await _transcripts.import_(session, conversation, user, upload), parsed.text)
    except AppError as exc:
        if exc.code != CODE_TRANSCRIPT_INVALID:
            raise
        outcome = "invalid"
        lines = _invalid_text(exc)
    details: dict[str, Any] = {"ref": parsed.text, "op": "import", "dry_run": data.dry_run, "outcome": outcome}
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "import_transcript",
        {
            **details,
            "mode": upload.mode,
            "force_links": upload.force_links,
            "force_redactions": upload.force_redactions,
            **principal_details(user),
        },
        project_id=project.id,
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Speakers
# ---------------------------------------------------------------------------


def _by_id(speakers: Sequence[SpeakerOut], speaker_id: int) -> list[SpeakerOut]:
    return [s for s in speakers if s.id == speaker_id]


def _by_label(speakers: Sequence[SpeakerOut], label: str) -> list[SpeakerOut]:
    """The speakers with *label* as written, else as listed (``name_in_line``), else ignoring case."""
    return (
        [s for s in speakers if s.label == label]
        or [s for s in speakers if name_in_line(s.label) == label]
        or [s for s in speakers if s.label.lower() == label.lower()]
    )


def _find_speaker(speakers: Sequence[SpeakerOut], mapping: SpeakerMapping, ref: str) -> SpeakerOut:
    """The one speaker *mapping* names by id or by label (as written, else ignoring case)."""
    label = " ".join((mapping.label or "").split())
    if (mapping.speaker_id is None) == (not label):
        raise ValidationError(message="op='map' needs either speaker_id or label (not both)", field="label")
    found = _by_id(speakers, mapping.speaker_id) if mapping.speaker_id is not None else _by_label(speakers, label)
    if len(found) != 1:
        raise ValidationError(
            message=f"No single speaker label like that in {ref}; list them with op='list'", field="label"
        )
    return found[0]


def _target(mapping: SpeakerMapping) -> dict[str, Any]:
    """The mapping target as ``SpeakerMappingIn`` fields: a user by login or id, a guest by name, or none."""
    user = (mapping.user or "").strip()
    guest = (mapping.external_name or "").strip()
    if bool(user) + bool(guest) + int(mapping.nobody) != 1:
        raise ValidationError(message="op='map' needs exactly one of user, external_name and nobody=true", field="user")
    if user:
        return {"user_id": int(user)} if user.isascii() and user.isdecimal() else {"user_login": user}
    return {"external_name": guest} if guest else {}


def _mapping_in(mapping: SpeakerMapping) -> SpeakerMappingIn:
    return validated(SpeakerMappingIn, {**_target(mapping), "add_participant": mapping.add_participant})


async def _meeting_speakers(
    session: AsyncSession, user: User, ref: str, op: str, mapping: SpeakerMapping | None = None
) -> str:
    """List a transcript's speaker labels and who each is, or map one label; see ``specivo_meeting_speakers``."""
    if op not in SPEAKER_OPS:
        raise ValidationError(message=f"Invalid op '{op}'. Must be one of: {', '.join(SPEAKER_OPS)}", field="op")
    mapping = mapping or SpeakerMapping()
    permission = Permission.MANAGE_MEETINGS if op == "map" else Permission.VIEW_MEETINGS
    parsed, project, meeting = await open_meeting(session, user, ref, permission)
    conversation = await conversations.get(session, meeting.conversation_id)
    speakers, _total = await _speakers.list_for_reader(session, conversation, user)
    details: dict[str, Any] = {"ref": parsed.text, "op": op, **principal_details(user)}
    if op == "list":
        await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, "meeting_speakers", details, project_id=project.id)
        if not speakers:
            return f"Speakers of {parsed.text}: none (no transcript yet)."
        return "\n".join([f"Speakers of {parsed.text}: {len(speakers)}", *(speaker_line(s) for s in speakers)])
    data = _mapping_in(mapping)
    speaker = _find_speaker(speakers, mapping, parsed.text)
    await _speakers.map(session, conversation, speaker.id, data, user)
    out = await _speakers.get_for_reader(session, conversation, speaker.id, user)
    details["speaker_id"] = speaker.id
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, "meeting_speakers", details, project_id=project.id)
    return "\n".join([f"Mapped a speaker of {parsed.text}:", speaker_line(out)])
