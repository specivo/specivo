"""MCP tools of the ``meetings`` toolset: list, show, create and update meetings.

Thin over the services the REST routes use (``MeetingService``,
``MeetingLinkService``, the series agenda, and the conversations facade for
the transcript's size and speakers): they check the module, the permissions,
visibility and the "on behalf of" rule, and write the domain audit events.
Each tool call writes one ``resource_access`` row of its own (``_log_tool``:
the tool, ``source=mcp``, the agent session and, for an agent, the person it
acts for).

Times print in the caller's zone, named in the output. Titles and names are
one line each; agenda, notes and summary go into the content block
(``meeting_common``), since they are text people wrote.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import ConflictError, ValidationError
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.tools.meeting_common import (
    local,
    open_meeting,
    participant_line,
    person,
    project_for_meetings,
    speaker_line,
    text_lines,
    validated,
    zone_of,
)
from specivo.mcp.untrusted import content_block, one_line
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.excerpt import parts_text
from specivo.schemas.meeting import (
    MAX_PARTICIPANTS,
    MeetingCreate,
    MeetingMediaOut,
    MeetingOut,
    MeetingUpdate,
    ParticipantsReplace,
)
from specivo.services import meeting_action_item_reads, meeting_participants, passage_link_reads
from specivo.services.entity_link_types import meeting_ref
from specivo.services.excerpt_service import ExcerptService
from specivo.services.meeting_link_service import MeetingLinkService
from specivo.services.meeting_series_agenda import MeetingAgendaService
from specivo.services.meeting_series_service import MeetingSeriesService
from specivo.services.meeting_service import MeetingFilters, MeetingService, parse_when, principal_details
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent

_meetings = MeetingService()
_links = MeetingLinkService()
_series = MeetingSeriesService()
_agenda = MeetingAgendaService()
_transcripts = conversations.TranscriptService()
_speakers = conversations.SpeakerService()

#: How many meetings one list call returns at most.
LIST_LIMIT_MAX = 100
#: The parts ``specivo_show_meeting(include=...)`` adds.
SHOW_INCLUDES: tuple[str, ...] = (
    "participants",
    "speakers",
    "links",
    "excerpts",
    "action_items",
    "proposals",
    "agenda",
)
#: How many passage links, excerpts and action items a part prints at most.
PART_ROWS_MAX = 100


@dataclass(frozen=True, slots=True)
class MeetingQuery:
    """The filters and page of ``specivo_list_meetings``."""

    date_from: str | None = None
    date_to: str | None = None
    status: str | None = None
    series: int | None = None
    has_transcript: bool | None = None
    limit: int = 20
    offset: int = 0


@dataclass(frozen=True, slots=True)
class People:
    """Who a create or update names: users by login, and guests (external participants) by name."""

    participants: Sequence[str] = ()
    guests: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class Shown:
    """What an ``include`` part renders from."""

    session: AsyncSession
    project: Project
    meeting: Meeting
    out: MeetingOut
    reader: User
    zone: str


IncludeRenderer = Callable[[Shown], Awaitable[list[str]]]


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


def _list_line(out: MeetingOut, zone: str) -> str:
    people = len(out.participants)
    return (
        f'{out.ref} {local(out.starts_at, zone)} "{one_line(out.title)}" '
        f"[{out.status}; transcript {out.transcript_status}; {people} participant{'' if people == 1 else 's'}]"
    )


async def _list_meetings(session: AsyncSession, user: User, project_key: str, query: MeetingQuery) -> str:
    """The project's meetings *user* may open, one line each; see ``specivo_list_meetings``."""
    if not 1 <= query.limit <= LIST_LIMIT_MAX:
        raise ValidationError(message=f"limit must be between 1 and {LIST_LIMIT_MAX}", field="limit")
    project = await project_for_meetings(session, user, project_key)
    filters = MeetingFilters(
        date_from=parse_when(query.date_from, "date_from"),
        date_to=parse_when(query.date_to, "date_to"),
        status=query.status,
        series_id=query.series,
        has_transcript=query.has_transcript,
    )
    meetings, total = await _meetings.list_for_reader(session, project, user, filters, query.offset, query.limit)
    items = await _meetings.to_out(session, project, meetings, user)
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "list_meetings",
        {"project_key": project.key, "op": "list", **principal_details(user)},
        project_id=project.id,
    )
    zone = zone_of(user.timezone)
    header = f"Meetings in {project.key} (times in {zone}): {len(items)} of {total}, newest first."
    if not items:
        return f"{header}\nNo meetings match."
    lines = [header, *(_list_line(out, zone) for out in items)]
    shown = query.offset + len(items)
    if shown < total:
        lines.append(f"More: call again with offset={shown}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Show
# ---------------------------------------------------------------------------


def _recording_line(media: MeetingMediaOut) -> str:
    facts = [f"{media.content_type}, {media.filesize} bytes", f"probe {media.probe_status or 'pending'}"]
    if media.duration_ms is not None:
        facts.append(f"duration {media.duration_ms // 1000} s")
    facts.append(f"playable {media.playable}")
    return f'Recording: "{one_line(media.filename)}" ({"; ".join(facts)})'


def _probe_lines(media: MeetingMediaOut, zone: str) -> list[str]:
    """What the probe found beyond the recording line: why it does not play, streams, warnings, a date hint."""
    optional = [
        f"Not playable: {one_line(media.unplayable_reason)}" if media.unplayable_reason else None,
        f"Probe error: {one_line(media.probe_error)}" if media.probe_error else None,
    ]
    if media.probe is not None and media.probe.streams:
        streams = ", ".join(f"{s.type} {s.codec or 'unknown'}" for s in media.probe.streams)
        optional.append(f"Streams: {media.probe.container or 'unknown'} container; {streams}")
    optional.extend(f"Warning: {w.code}: {one_line(w.message)}" for w in media.warnings)
    if media.suggested_starts_at is not None:
        optional.append(f"The recording says it started {local(media.suggested_starts_at, zone)} (not applied)")
    return [line for line in optional if line]


def _media_lines(media: MeetingMediaOut | None, media_url: str | None, zone: str) -> list[str]:
    lines = [] if media is None else [_recording_line(media), *_probe_lines(media, zone)]
    return [*lines, f"Recording link: {one_line(media_url)}"] if media_url else lines


def _optional_lines(out: MeetingOut, zone: str) -> list[str]:
    """The lines of the fields a meeting may leave empty."""
    optional = [
        f"Verified by {person(out.verified_by)}" if out.verified_by is not None else None,
    ]
    if out.fixed_version_id is not None or out.sprint_id is not None:
        optional.append(f"Version id: {out.fixed_version_id or '-'}. Sprint id: {out.sprint_id or '-'}.")
    if out.series_id is not None:
        occurrence = f", occurrence {local(out.occurrence_at, zone)}" if out.occurrence_at is not None else ""
        optional.append(f"Series id: {out.series_id}{occurrence}")
    return [line for line in optional if line]


def _field_lines(out: MeetingOut, zone: str, passages: int) -> list[str]:
    when = local(out.starts_at, zone)
    if out.ends_at is not None:
        when += f" to {local(out.ends_at, zone)}"
    planned = "" if out.timezone == zone else f"; planned in {out.timezone}"
    return [
        f'{out.ref} "{one_line(out.title)}"',
        f"When: {when} ({zone}{planned})",
        f"Status: {out.status}. Visibility: {out.visibility}. Participants: {len(out.participants)}.",
        f"Transcript: {out.transcript_status}, {passages} passage{'' if passages == 1 else 's'}.",
        *_optional_lines(out, zone),
        f"Author: {person(out.author)}. lock_version={out.lock_version}",
        *_media_lines(out.media, out.media_url, zone),
    ]


async def _participants(shown: Shown) -> list[str]:
    return (
        ["Participants:", *(participant_line(p) for p in shown.out.participants)]
        if shown.out.participants
        else ["Participants: none"]
    )


async def _speaker_part(shown: Shown) -> list[str]:
    conversation = await conversations.get(shown.session, shown.meeting.conversation_id)
    speakers, _total = await _speakers.list_for_reader(shown.session, conversation, shown.reader)
    return ["Speakers:", *(speaker_line(s) for s in speakers)] if speakers else ["Speakers: none"]


def _more(total: int, shown: int) -> list[str]:
    return [f"- ... and {total - shown} more"] if total > shown else []


async def _link_part(shown: Shown) -> list[str]:
    links = await _links.list_for_reader(shown.session, shown.meeting, shown.reader)
    rows = [f'- {one_line(link.target_ref)} "{one_line(link.target_title)}" ({link.target_type})' for link in links]
    out = ["Links:", *rows] if rows else ["Links: none"]
    cited, total = await passage_link_reads.links_for_reader(
        shown.session, shown.meeting, shown.reader, limit=PART_ROWS_MAX
    )
    passage_rows = [
        f"- #{link.id} excerpt {link.excerpt_id} ({parts_text(link.parts)}) -> {one_line(link.target_ref)} "
        f'"{one_line(link.target_title)}" ({link.link_type})'
        for link in cited
    ]
    if not passage_rows:
        return [*out, "Passage links: none"]
    return [*out, "Passage links:", *passage_rows, *_more(total, len(passage_rows))]


async def _excerpt_part(shown: Shown) -> list[str]:
    excerpts, total = await ExcerptService().list(shown.session, shown.meeting, shown.reader, limit=PART_ROWS_MAX)
    if not excerpts:
        return ["Excerpts: none"]
    rows = [f"- excerpt {e.id}: {parts_text(e.parts)} ({e.origin})" for e in excerpts]
    titles = [f"excerpt {e.id}: {one_line(e.title)}" for e in excerpts if e.title]
    return ["Excerpts:", *rows, *_more(total, len(rows)), *content_block(titles, "excerpt titles")]


async def _action_item_part(shown: Shown) -> list[str]:
    items = await meeting_action_item_reads.for_meeting(shown.session, shown.meeting, shown.reader)
    if not items:
        return ["Action items: none"]
    rows = [
        f"#{item.id} [{item.state}] "
        + (f"({parts_text(item.parts)}) " if item.parts else "")
        + (f"due {item.due_date} " if item.due_date else "")
        + (f"issue {one_line(item.issue.ref)} " if item.issue else "")
        + f": {one_line(item.text)}"
        for item in items[:PART_ROWS_MAX]
    ]
    return ["Action items:", *content_block(rows, "action items"), *_more(len(items), len(rows))]


async def _agenda_part(shown: Shown) -> list[str]:
    target = await _series.agenda_for_meeting(shown.session, shown.meeting, shown.reader)
    agenda = await _agenda.build(shown.session, shown.project, target, shown.reader)
    lines = [f"Agenda (series id {agenda.series_id})" if agenda.series_id is not None else "Agenda (no series)"]
    lines.extend(f'- standing topic {one_line(i.issue_ref)} "{one_line(i.subject)}"' for i in agenda.standing_topics)
    items = [
        f"| open action item from {item.meeting_ref}"
        + (f" ({one_line(item.issue_ref)})" if item.issue_ref else "")
        + f": {one_line(item.text)}"
        for item in agenda.action_items
    ]
    if agenda.previous_meeting_ref is not None:
        lines.append(f"- previous meeting: {agenda.previous_meeting_ref}")
        lines.extend(
            f'- open issue of the previous meeting {one_line(i.issue_ref)} "{one_line(i.subject)}"'
            for i in agenda.previous_meeting_issues
        )
    if len(lines) == 1 and not items:
        lines.append("- nothing from the series; the meeting's own agenda text is in the content block")
    return [*lines, *content_block(items, "open action items")]


async def _proposal_part(shown: Shown) -> list[str]:
    from specivo.mcp.tools.meeting_proposals import show_part

    return await show_part(shown.session, shown.meeting, shown.reader)


#: The renderer of each ``include`` part.
_INCLUDES: dict[str, IncludeRenderer] = {
    "participants": _participants,
    "speakers": _speaker_part,
    "links": _link_part,
    "excerpts": _excerpt_part,
    "action_items": _action_item_part,
    "proposals": _proposal_part,
    "agenda": _agenda_part,
}


def register_include(name: str, renderer: IncludeRenderer) -> None:
    """Render the ``include`` part *name* (one of :data:`SHOW_INCLUDES`) with *renderer* from now on.

    The hook for parts other modules own, such as action items once meetings record them.
    """
    if name not in SHOW_INCLUDES:
        raise ValueError(f"Unknown include part {name!r}")
    _INCLUDES[name] = renderer


async def _show_meeting(session: AsyncSession, user: User, ref: str, include: Sequence[str]) -> str:
    """A meeting's fields, the parts *include* names, then its agenda, notes and summary as content."""
    unknown = [part for part in include if part not in _INCLUDES]
    if unknown:
        raise ValidationError(
            message=f"Unknown include {', '.join(map(repr, unknown))}. Use any of: {', '.join(SHOW_INCLUDES)}",
            field="include",
        )
    parsed, project, meeting = await open_meeting(session, user, ref)
    out = (await _meetings.to_out(session, project, [meeting], user))[0]
    passages = await _transcripts.count(session, await conversations.get(session, meeting.conversation_id))
    zone = zone_of(user.timezone)
    lines = _field_lines(out, zone, passages)
    shown = Shown(session, project, meeting, out, user, zone)
    for part in dict.fromkeys(include):
        lines.extend(await _INCLUDES[part](shown))
    lines.extend(
        content_block(
            [
                *text_lines("Location", out.location),
                *text_lines("Agenda", out.agenda),
                *text_lines("Notes", out.notes),
                *text_lines("Summary", out.summary),
            ],
            "meeting text",
        )
    )
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "show_meeting",
        {"ref": parsed.text, "op": "show", "include": list(dict.fromkeys(include)), **principal_details(user)},
        project_id=project.id,
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Create and update
# ---------------------------------------------------------------------------


async def _participant_entries(
    session: AsyncSession, user: User, people: People, known: Collection[int] = ()
) -> list[dict[str, Any]]:
    """The REST participant entries for *people*: users by login (422 for one that cannot be named), then guests.

    *known* are the user ids of the meeting's current participants: an inactive one may be named to keep them.
    """
    if len(people.participants) + len(people.guests) > MAX_PARTICIPANTS:
        raise ValidationError(message=f"Name at most {MAX_PARTICIPANTS} participants and guests", field="participants")
    user_ids = await meeting_participants.user_ids_by_login(session, user, people.participants, known)
    return [*({"user_id": uid} for uid in user_ids), *({"external_name": name} for name in people.guests)]


def _audit_details(ref: str, op: str, user: User, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ref": ref, "op": op, **(extra or {}), **principal_details(user)}


async def _create_meeting(
    session: AsyncSession, user: User, project_key: str, fields: dict[str, Any], people: People
) -> str:
    """Create a meeting from REST's fields (``MeetingCreate``); see ``specivo_create_meeting``."""
    project = await project_for_meetings(session, user, project_key, Permission.MANAGE_MEETINGS)
    entries = await _participant_entries(session, user, people)
    data = validated(MeetingCreate, {**fields, "participants": entries})
    meeting = await _meetings.create(session, project, data, user)
    await session.refresh(meeting)
    ref = meeting_ref(project.key, meeting.number)
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "create_meeting",
        _audit_details(ref, "create", user),
        project_id=project.id,
    )
    zone = zone_of(user.timezone)
    return (
        f'Created {ref} "{one_line(meeting.title)}" at {local(meeting.starts_at, zone)} ({zone}), '
        f"{meeting.visibility} visibility, {len(entries)} participants named. lock_version={meeting.lock_version}"
    )


async def _update_meeting(
    session: AsyncSession,
    user: User,
    ref: str,
    changes: dict[str, Any],
    people: People | None,
    lock_version: int | None,
) -> str:
    """Change the fields in *changes* (``MeetingUpdate``), then replace the participants when *people* is given."""
    parsed, _project, meeting = await open_meeting(session, user, ref, Permission.MANAGE_MEETINGS)
    before = meeting.lock_version
    if lock_version is not None and lock_version != before:
        raise ConflictError("The meeting was changed by someone else; read it again (specivo_show_meeting) and retry")
    wanted = None
    if people is not None:
        # Only widens the login lookup; the ids are checked again under the meeting's row lock.
        known = await meeting_participants.user_ids_of(session, meeting.id)
        entries = await _participant_entries(session, user, people, known)
        wanted = validated(ParticipantsReplace, {"participants": entries}).participants
    data = validated(MeetingUpdate, {"lock_version": before, **changes}) if changes else None
    meeting = await _meetings.update_with_participants(session, meeting, data, wanted, user)
    await session.refresh(meeting)
    changed = meeting.lock_version != before
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "update_meeting",
        _audit_details(parsed.text, "update", user, {"fields": sorted(changes), "participants": people is not None}),
        project_id=meeting.project_id,
    )
    if not changed:
        return f"No change to {parsed.text}. lock_version={meeting.lock_version}"
    return f"Updated {parsed.text}. lock_version={meeting.lock_version}"
