"""Meetings API: meetings, participants, links, and transcripts (preview, import, passages).

All routes are under ``/projects/{key}/meetings/`` and address a meeting by
its number. With the meetings module off, or without ``view_meetings``, every
route answers 404; a meeting the caller may not open is 404 too and is left
out of lists and counts. An agent acting for a person opens only the
meetings that person may open too (``meeting_visibility``, rule 5), on every
route. Writes need ``manage_meetings`` (deleting:
``delete_meetings``) and answer 403 without it. See
``specivo.services.meeting_access`` and ``meeting_visibility``.

Transcripts: ``POST /{n}/transcript/preview/`` and ``POST /{n}/transcript/``
need ``manage_meetings`` and take multipart (``file``) or JSON
(``content``), at most ``MEETING_TRANSCRIPT_MAX_SIZE_MB`` (413); a fatal
parse error is 422 ``transcript_invalid``. ``GET /{n}/passages/`` needs only
to be able to open the meeting. The body is read only after those checks.

Speakers: ``GET /{n}/speakers/`` needs only to open the meeting;
``PATCH /{n}/speakers/{id}/`` maps a label and needs ``manage_meetings``
(``specivo.conversations.services.speaker_service``).

Review: ``PATCH /{n}/passages/{number}/`` (text, speaker; ``lock_version``),
``POST .../split/``, ``POST .../merge/``, ``DELETE /{n}/passages/{number}/``,
``POST|DELETE /{n}/verify/`` need ``manage_meetings``; verify needs a signed-in
session (403 ``api_key_not_allowed`` for any API key). ``GET /{n}/revisions/``
(``passage`` narrows to one number) needs only to open the meeting
(``specivo.conversations.services.transcript_review``, ``passage_revisions``).

Redaction: ``POST /{n}/passages/{number}/redact/`` needs ``manage_meetings`` and
a signed-in session (403 ``api_key_not_allowed`` for any API key);
``GET /{n}/redactions/`` needs only to open the meeting and shows what was
hidden only to a signed-in administrator (``specivo.conversations.services.transcript_redaction``).
``POST /{n}/redactions/{id}/purge/`` (body ``{"confirm": true}``) deletes the
hidden text for good: a signed-in global or project administrator only (403
``api_key_not_allowed`` for any API key, 403 ``permission_denied`` for
anyone else, 422 ``confirmation_required`` without ``confirm``).
``POST /{n}/redactions/{id}/undo/`` (body ``{"confirm": true}``) shows what a
redaction hid to every reader again: a signed-in instance administrator only
(403 ``api_key_not_allowed`` for any API key and a login token, 403
``permission_denied`` for anyone else, project administrators included), 409
``redaction_purged`` after a purge (``specivo.conversations.services.redaction_undo``).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.transcript_upload import read_upload
from specivo.conversations import api as conversations
from specivo.conversations.schemas.speaker import SpeakerMappingIn, SpeakerOut
from specivo.conversations.schemas.transcript import (
    PassageOut,
    TranscriptContentIn,
    TranscriptImportOut,
    TranscriptOptions,
    TranscriptPreviewOut,
)
from specivo.conversations.schemas.transcript_review import (
    PassageEditIn,
    PassageMergeIn,
    PassageRedactIn,
    PassageRedactionOut,
    PassageRedactionPurgeIn,
    PassageRedactionUndoIn,
    PassageRedactionUndoOut,
    PassageRevisionOut,
    PassageSplitIn,
    TranscriptChangeOut,
    TranscriptVerificationOut,
)
from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.security import get_current_user
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.meeting import (
    MeetingCreate,
    MeetingLinkCreate,
    MeetingLinkOut,
    MeetingListResponse,
    MeetingOut,
    MeetingStatus,
    MeetingUpdate,
    ParticipantsReplace,
)
from specivo.schemas.meeting_series import AgendaOut
from specivo.schemas.passage_link import PassageRedactOut
from specivo.services import passage_link_guards, quote_copies, transcript_access
from specivo.services.meeting_access import meeting_not_found, require_access
from specivo.services.meeting_link_service import MeetingLinkService
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_series_agenda import MeetingAgendaService
from specivo.services.meeting_series_service import MeetingSeriesService
from specivo.services.meeting_service import MeetingFilters, MeetingService, parse_when
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService

router = APIRouter(tags=["meetings"])
_projects = ProjectService()
_meetings = MeetingService()
_links = MeetingLinkService()
_series = MeetingSeriesService()
_agenda = MeetingAgendaService()
_transcripts = conversations.TranscriptService()
_speakers = conversations.SpeakerService()
_review = conversations.TranscriptReviewService()
_revisions = conversations.RevisionReader()

_BASE = "/projects/{project_key}/meetings"
#: Answers that may carry redacted text are kept by no cache, so a purge leaves no copy in a browser.
_NO_STORE = "private, no-store"


async def _project(db: AsyncSession, project_key: str, user: User) -> Project:
    """The project, if the caller may reach it (404 otherwise)."""
    return await _projects.get_readable_by_key(db, project_key.upper(), user)


async def _meeting(
    db: AsyncSession, project_key: str, number: int, user: User, permission: Permission, request: Request
) -> tuple[Project, Meeting]:
    """The meeting the caller may open, after the module and the view check; then *permission* (403)."""
    return await find_meeting(db, project_key, number, user, permission, request=request)


async def _conversation(db: AsyncSession, meeting: Meeting) -> conversations.Conversation:
    """The meeting's conversation, which holds its transcript."""
    return await conversations.get(db, meeting.conversation_id)


async def _one_out(db: AsyncSession, project: Project, meeting: Meeting, user: User) -> MeetingOut:
    out = (await _meetings.to_out(db, project, [meeting], user))[0]
    out.links = await _links.list_for_reader(db, meeting, user)
    return out


def _list_filters(
    date_from: str | None = Query(None, alias="from", max_length=40, description="A day or an instant"),
    date_to: str | None = Query(None, alias="to", max_length=40, description="A day (inclusive) or an instant"),
    meeting_status: MeetingStatus | None = Query(None, alias="status"),
    participant: int | None = Query(None, gt=0, description="A user id: meetings they take part in"),
    series_id: int | None = Query(None, gt=0, description="A meeting series: its meetings"),
    has_transcript: bool | None = Query(None, description="true: with a transcript; false: without one"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
) -> MeetingFilters:
    """The list filters; a day counts in the caller's time zone, ``to`` as a day includes that day."""
    return MeetingFilters(
        date_from=parse_when(date_from, "from"),
        date_to=parse_when(date_to, "to"),
        status=meeting_status,
        participant_id=participant,
        series_id=series_id,
        has_transcript=has_transcript,
        ascending=order == "asc",
    )


@router.get(f"{_BASE}/", response_model=MeetingListResponse)
async def list_meetings(
    project_key: str,
    request: Request,
    filters: MeetingFilters = Depends(_list_filters),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> MeetingListResponse:
    """The project's meetings the caller may open, newest first; days are in the caller's time zone.

    ``media_bytes`` is the size of the recordings of every meeting the caller
    may open in the project, whatever the filters.
    """
    project = await _project(db, project_key, current_user)
    await require_access(db, current_user, project, request=request)
    meetings, total = await _meetings.list_for_reader(db, project, current_user, filters, offset, limit)
    items = await _meetings.to_out(db, project, meetings, current_user)
    media_bytes = await _meetings.media_bytes(db, project, current_user)
    return MeetingListResponse(total_count=total, offset=offset, limit=limit, items=items, media_bytes=media_bytes)


@router.post(f"{_BASE}/", response_model=MeetingOut, status_code=status.HTTP_201_CREATED)
async def create_meeting(
    project_key: str,
    data: MeetingCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    project = await _project(db, project_key, current_user)
    await require_access(db, current_user, project, Permission.MANAGE_MEETINGS, request=request)
    meeting = await _meetings.create(db, project, data, current_user)
    await db.refresh(meeting)
    return await _one_out(db, project, meeting, current_user)


@router.get(f"{_BASE}/{{number}}/", response_model=MeetingOut)
async def get_meeting(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    project, meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    return await _one_out(db, project, meeting, current_user)


@router.get(f"{_BASE}/{{number}}/agenda/", response_model=AgendaOut)
async def get_agenda(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> AgendaOut:
    """The meeting's agenda: its own text and, for a meeting of a series you may open, the series' parts."""
    project, meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    target = await _series.agenda_for_meeting(db, meeting, current_user)
    return await _agenda.build(db, project, target, current_user)


@router.patch(f"{_BASE}/{{number}}/", response_model=MeetingOut)
async def update_meeting(
    project_key: str,
    number: int,
    data: MeetingUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    project, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    meeting = await _meetings.update(db, meeting, data, current_user)
    await db.refresh(meeting)
    return await _one_out(db, project, meeting, current_user)


@router.delete(f"{_BASE}/{{number}}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_meeting(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.DELETE_MEETINGS, request)
    await _meetings.delete(db, meeting, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(f"{_BASE}/{{number}}/participants/", response_model=MeetingOut)
async def replace_participants(
    project_key: str,
    number: int,
    data: ParticipantsReplace,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    project, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    await _meetings.replace_participants(db, meeting, data.participants, current_user)
    await db.refresh(meeting)
    return await _one_out(db, project, meeting, current_user)


@router.get(f"{_BASE}/{{number}}/links/", response_model=list[MeetingLinkOut])
async def list_links(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> list[MeetingLinkOut]:
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    return await _links.list_for_reader(db, meeting, current_user)


@router.post(f"{_BASE}/{{number}}/links/", response_model=MeetingLinkOut, status_code=status.HTTP_201_CREATED)
async def add_link(
    project_key: str,
    number: int,
    data: MeetingLinkCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingLinkOut:
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    link = await _links.add(db, meeting, data.target, current_user)
    for out in await _links.list_for_reader(db, meeting, current_user):
        if out.id == link.id:
            return out
    raise meeting_not_found()  # pragma: no cover - the caller saw the target a moment ago


@router.delete(f"{_BASE}/{{number}}/links/{{link_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def remove_link(
    project_key: str,
    number: int,
    link_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    await _links.remove(db, meeting, link_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Transcript and passages
# ---------------------------------------------------------------------------

_OPTION_PROPERTIES = TranscriptOptions.model_json_schema()["properties"]
_UPLOAD_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}, **_OPTION_PROPERTIES},
                }
            },
            "application/json": {"schema": TranscriptContentIn.model_json_schema()},
        },
    }
}


@router.post(f"{_BASE}/{{number}}/transcript/preview/", response_model=TranscriptPreviewOut, openapi_extra=_UPLOAD_BODY)
async def preview_transcript(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptPreviewOut:
    """Parse a transcript and report what an import would store; nothing is stored.

    403 ``transcript_purged_redactions`` when a redaction of the meeting was purged: no import is taken then.
    """
    _project_row, meeting = await transcript_access.authorize(db, project_key, number, current_user, request)
    conversation = await _conversation(db, meeting)
    await conversations.refuse_purged_import(db, conversation)
    await conversations.release_connection(db)  # no pooled connection is held while the body arrives
    upload = await read_upload(request)
    return await _transcripts.preview(db, upload, conversation=conversation)


@router.post(
    f"{_BASE}/{{number}}/transcript/",
    response_model=TranscriptImportOut,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_UPLOAD_BODY,
)
async def import_transcript(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptImportOut:
    """Import a transcript, ``mode`` ``replace`` or ``append``.

    409 until every consequence is confirmed: ``force_links`` for a replace of linked passages
    (``transcript_has_links``), ``force_redactions`` for a transcript with redactions
    (``transcript_has_redactions``); both missing is ``transcript_needs_confirmation``. The
    error's ``details.confirmations`` lists each ``code`` with its ``flag``.

    Importing over a transcript with redactions brings the hidden words back, so only an instance
    administrator signed in in a browser may do it: anyone else (API keys, agents, login tokens)
    gets 403 ``transcript_redactions_forbidden`` whatever the flags, after the 409 (audited).
    Once a redaction of the meeting was purged, nobody may import, administrators included:
    403 ``transcript_purged_redactions`` whatever the flags, before the 409 (audited).
    """
    _project_row, meeting = await transcript_access.authorize(db, project_key, number, current_user, request)
    await conversations.release_connection(db)  # no pooled connection is held while the body arrives
    upload = await read_upload(request)
    return await _transcripts.import_(db, await _conversation(db, meeting), current_user, upload, request)


@router.get(f"{_BASE}/{{number}}/passages/", response_model=PaginatedResponse[PassageOut])
async def list_passages(
    project_key: str,
    number: int,
    request: Request,
    speaker: str | None = Query(None, max_length=200, description="A speaker label as written in the transcript"),
    from_number: int | None = Query(None, gt=0, description="Start at this passage, in reading order"),
    q: str | None = Query(None, max_length=200, description="Words the text contains (ignoring case)"),
    offset: int = Query(0, ge=0),
    limit: int = Query(MAX_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[PassageOut]:
    """The meeting's passages in reading order; text and speaker labels are plain text."""
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    filters = conversations.PassageFilters(speaker=speaker, from_number=from_number, q=(q or "").strip() or None)
    items, total = await _transcripts.list_passages(
        db, await _conversation(db, meeting), current_user, filters, offset, limit
    )
    return PaginatedResponse[PassageOut](total_count=total, offset=offset, limit=limit, items=items)


# ---------------------------------------------------------------------------
# Speakers
# ---------------------------------------------------------------------------


@router.get(f"{_BASE}/{{number}}/speakers/", response_model=PaginatedResponse[SpeakerOut])
async def list_speakers(
    project_key: str,
    number: int,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(MAX_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[SpeakerOut]:
    """The transcript's speaker labels in order of first appearance, with passage counts and who each one is."""
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    items, total = await _speakers.list_for_reader(
        db, await _conversation(db, meeting), current_user, offset=offset, limit=limit
    )
    return PaginatedResponse[SpeakerOut](total_count=total, offset=offset, limit=limit, items=items)


@router.patch(f"{_BASE}/{{number}}/speakers/{{speaker_id}}/", response_model=SpeakerOut)
async def map_speaker(
    project_key: str,
    number: int,
    speaker_id: int,
    data: SpeakerMappingIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SpeakerOut:
    """Map a speaker label to a user, an external participant (by id, or by name: found or created) or nobody.

    Needs ``manage_meetings`` (403). A mapping grants the person no access to
    the meeting; ``add_participant`` makes them a participant as well.
    """
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    await _speakers.map(db, await _conversation(db, meeting), speaker_id, data, current_user)
    return await _speakers.get_for_reader(db, await _conversation(db, meeting), speaker_id, current_user)


# ---------------------------------------------------------------------------
# Review: edit, split, merge, delete, verify, history
# ---------------------------------------------------------------------------


@router.patch(f"{_BASE}/{{number}}/passages/{{passage_number}}/", response_model=TranscriptChangeOut)
async def edit_passage(
    project_key: str,
    number: int,
    passage_number: int,
    data: PassageEditIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptChangeOut:
    """Change a passage's text and/or speaker; 409 ``conflict_lock_version`` when it changed since it was read."""
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await _review.edit(db, await _conversation(db, meeting), passage_number, data, current_user)


@router.post(f"{_BASE}/{{number}}/passages/{{passage_number}}/split/", response_model=TranscriptChangeOut)
async def split_passage(
    project_key: str,
    number: int,
    passage_number: int,
    data: PassageSplitIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptChangeOut:
    """Split a passage at a code point offset; the second part gets a new number. 422 ``bad_split_point``."""
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await _review.split(db, await _conversation(db, meeting), passage_number, data, current_user)


@router.post(f"{_BASE}/{{number}}/passages/{{passage_number}}/merge/", response_model=TranscriptChangeOut)
async def merge_passage(
    project_key: str,
    number: int,
    passage_number: int,
    request: Request,
    data: PassageMergeIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptChangeOut:
    """Merge a passage with the next one; 422 ``different_speakers`` unless ``force``."""
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await _review.merge(
        db, await _conversation(db, meeting), passage_number, data or PassageMergeIn(), current_user
    )


@router.delete(f"{_BASE}/{{number}}/passages/{{passage_number}}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_passage(
    project_key: str,
    number: int,
    passage_number: int,
    request: Request,
    lock_version: int | None = Query(None, description="When given, 409 if the passage changed since"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete a passage; 409 ``passage_has_links`` while it is linked (worded for the links the caller may see)."""
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    try:
        await _review.delete(db, await _conversation(db, meeting), passage_number, current_user, lock_version)
    except AppError as exc:
        if exc.code != conversations.PASSAGE_HAS_LINKS:
            raise
        # The refusal came before any write, so the session still reads.
        raise await passage_link_guards.delete_refusal(db, current_user, meeting, passage_number) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(f"{_BASE}/{{number}}/verify/", response_model=TranscriptVerificationOut)
async def verify_transcript(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptVerificationOut:
    """Mark the transcript verified. A person's act: any API key gets 403 ``api_key_not_allowed``."""
    # The service refuses any API key (403 api_key_not_allowed) after this check, so an agent's probe of a
    # meeting hidden by its person is audited as on the other writes.
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await _review.verify(db, await _conversation(db, meeting), current_user)


@router.delete(f"{_BASE}/{{number}}/verify/", response_model=TranscriptVerificationOut)
async def unverify_transcript(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptVerificationOut:
    """Take the verified mark back; the transcript is ``imported`` again."""
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await _review.unverify(db, await _conversation(db, meeting), current_user)


@router.get(f"{_BASE}/{{number}}/revisions/", response_model=PaginatedResponse[PassageRevisionOut])
async def list_revisions(
    project_key: str,
    number: int,
    request: Request,
    response: Response,
    passage: int | None = Query(None, gt=0, description="Only the changes that involved this passage number"),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[PassageRevisionOut]:
    """The transcript's history, oldest first: who changed what, through which key and on whose behalf."""
    response.headers["Cache-Control"] = _NO_STORE  # may carry redacted text for an administrator
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    items, total = await _revisions.list_for_reader(
        db, await _conversation(db, meeting), current_user, passage=passage, offset=offset, limit=limit
    )
    return PaginatedResponse[PassageRevisionOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_BASE}/{{number}}/passages/{{passage_number}}/redact/", response_model=PassageRedactOut)
async def redact_passage(
    project_key: str,
    number: int,
    passage_number: int,
    request: Request,
    response: Response,
    data: PassageRedactIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PassageRedactOut:
    """Hide a span of a passage (``start``, ``end``), or all of it, and its history from all but administrators.

    A signed-in person's act: any API key gets 403 ``api_key_not_allowed``. Never refused because the words
    were copied into issues: ``quote_copies`` lists the issues that still hold a copy (the ones the caller
    may see by ref and title, the others as ``hidden_count``), which the redaction does not change.
    """
    # As for verify, the service refuses any API key after this check, so a probe of a hidden meeting is audited.
    response.headers["Cache-Control"] = _NO_STORE
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await quote_copies.redact(db, meeting, passage_number, data or PassageRedactIn(), current_user)


@router.get(f"{_BASE}/{{number}}/redactions/", response_model=PaginatedResponse[PassageRedactionOut])
async def list_redactions(
    project_key: str,
    number: int,
    request: Request,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[PassageRedactionOut]:
    """The transcript's redactions, oldest first; the hidden text only for a signed-in administrator."""
    response.headers["Cache-Control"] = _NO_STORE  # the hidden text, for an administrator
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    items, total = await conversations.redactions_for_reader(
        db, await _conversation(db, meeting), current_user, offset=offset, limit=limit
    )
    return PaginatedResponse[PassageRedactionOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_BASE}/{{number}}/redactions/{{redaction_id}}/purge/", response_model=PassageRedactionOut)
async def purge_redaction(
    project_key: str,
    number: int,
    redaction_id: uuid.UUID,
    request: Request,
    data: PassageRedactionPurgeIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PassageRedactionOut:
    """Delete what a redaction hid, for good: nobody, administrators included, can read it afterwards.

    A signed-in global or project administrator's act: any API key gets 403 ``api_key_not_allowed``.
    Needs ``{"confirm": true}``. A second purge changes nothing.
    """
    # As for redact, the service refuses any API key after this check, so a probe of a hidden meeting is audited.
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await _review.purge_redaction(
        db, await _conversation(db, meeting), redaction_id, data or PassageRedactionPurgeIn(), current_user
    )


@router.post(f"{_BASE}/{{number}}/redactions/{{redaction_id}}/undo/", response_model=PassageRedactionUndoOut)
async def undo_redaction(
    project_key: str,
    number: int,
    redaction_id: uuid.UUID,
    request: Request,
    response: Response,
    data: PassageRedactionUndoIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PassageRedactionUndoOut:
    """Undo a redaction: every reader of the meeting sees what it hid again (``span_placed``: back in the passage).

    A signed-in instance administrator's act: any API key or login token gets 403 ``api_key_not_allowed``.
    Needs ``{"confirm": true}``; 409 ``redaction_purged`` once its text was purged.
    """
    # As for purge, the service refuses keys and non-administrators after this check, so a probe is audited.
    response.headers["Cache-Control"] = _NO_STORE
    _project_row, meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    return await _review.undo_redaction(
        db, await _conversation(db, meeting), redaction_id, data or PassageRedactionUndoIn(), current_user
    )
