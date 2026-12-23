"""What the meeting web pages read: the two lists, a page of the transcript, the form's choices, the history.

The pages (``specivo.web.pages.meetings``) check the module, the permission
and the meeting the same way the REST routes do (``meeting_lookup``); this
module only reads, for a reader already allowed in, through the services the
REST routes use, so a page never shows what the API would hide:

- **Lists** go through ``MeetingService.list_for_reader``: a meeting the
  reader may not open is neither listed nor counted.
- **Transcript pages** go through the conversations facade
  (``TranscriptService.list_passages``), in reading order, 200 passages at a
  time. A page can be asked to reach a given passage (``through``): it then
  runs on to the end of the page that holds it, so a link to a passage far
  down the transcript loads it without leaving a gap. Review mode asks for
  the passages an edit changed by number (``numbers``), to redraw them.
- **History** goes through ``RevisionReader.list_for_reader``, the latest
  changes first, a page of ``HISTORY_PAGE_SIZE`` at a time (offset paging,
  as the REST route pages), optionally those of one passage number.
- **Speakers** for review mode's speaker select go through
  ``SpeakerService.list_for_reader``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGES
from specivo.core.exceptions import ValidationError
from specivo.models.sprint import Sprint
from specivo.services.meeting_service import MeetingFilters, MeetingService
from specivo.services.version_service import VersionService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.schemas.speaker import SpeakerOut
    from specivo.conversations.schemas.transcript import PassageOut
    from specivo.conversations.schemas.transcript_review import PassageRevisionOut
    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.models.version import Version

#: Passages on one page of the transcript view.
TRANSCRIPT_PAGE_SIZE = 200
#: Upcoming meetings shown above the past ones.
UPCOMING_LIMIT = 20
#: Revisions on one page of the History tab.
HISTORY_PAGE_SIZE = 50
#: Passages review mode may ask for by number at once (an edit changes at most two).
REDRAW_LIMIT = 20
#: Speakers review mode's speaker select offers (the speaker screen's limit).
SPEAKER_CHOICES = 500
#: The period filter: days either side of now (empty is any time).
PERIOD_DAYS: dict[str, int] = {"7": 7, "30": 30, "90": 90, "365": 365}

_meetings = MeetingService()
_transcripts = conversations.TranscriptService()
_revisions = conversations.RevisionReader()
_speakers = conversations.SpeakerService()
ONE_MICROSECOND = timedelta(microseconds=1)


@dataclass(frozen=True, slots=True)
class ListQuery:
    """The filters of the meeting list: a period around now (``PERIOD_DAYS`` key or ""), transcript or not, a series.

    ``series_id`` 0 lists nothing: the series asked for is one the reader may not open.
    """

    period: str = ""
    has_transcript: bool | None = None
    series_id: int | None = None

    @property
    def days(self) -> int | None:
        return PERIOD_DAYS.get(self.period)


@dataclass(frozen=True, slots=True)
class MeetingLists:
    """The upcoming meetings (soonest first) and one page of the past ones (latest first), with their counts."""

    upcoming: list[Meeting]
    upcoming_total: int
    past: list[Meeting]
    past_total: int


@dataclass(frozen=True, slots=True)
class TranscriptPage:
    """Passages from *offset* in reading order, how many there are, where the next page starts (None: the end).

    ``previous_speaker`` is the speaker of the passage just before *offset*,
    so a page that starts in the middle of a speaker's turn does not repeat
    their name. With ``query`` the passages are the matches of a search.
    """

    passages: list[PassageOut]
    total: int
    offset: int
    next_offset: int | None
    previous_speaker: int | str | None
    query: str = ""

    @property
    def next_page(self) -> int | None:
        """The 1-based number of the page of ``TRANSCRIPT_PAGE_SIZE`` passages that starts at *next_offset*."""
        return None if self.next_offset is None else self.next_offset // TRANSCRIPT_PAGE_SIZE + 1


def speaker_key(passage: PassageOut) -> int | str | None:
    """What makes two passages one speaker's turn: the speaker row, else the label."""
    return passage.speaker_id if passage.speaker_id is not None else passage.speaker


class MeetingPageService:
    """See the module docstring."""

    async def lists(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
        query: ListQuery,
        *,
        now: datetime,
        past_offset: int,
        past_limit: int,
    ) -> MeetingLists:
        """Meetings from *now* on and before it that *reader* may open, within the period when one is set."""
        span = timedelta(days=query.days) if query.days is not None else None
        upcoming_filters = MeetingFilters(
            date_from=now,
            date_to=now + span if span is not None else None,
            has_transcript=query.has_transcript,
            series_id=query.series_id,
            ascending=True,
        )
        past_filters = MeetingFilters(
            date_from=now - span if span is not None else None,
            date_to=now - ONE_MICROSECOND,
            has_transcript=query.has_transcript,
            series_id=query.series_id,
        )
        upcoming, upcoming_total = await _meetings.list_for_reader(
            session, project, reader, upcoming_filters, 0, UPCOMING_LIMIT
        )
        past, past_total = await _meetings.list_for_reader(
            session, project, reader, past_filters, past_offset, past_limit
        )
        return MeetingLists(upcoming, upcoming_total, past, past_total)

    async def transcript_page(
        self,
        session: AsyncSession,
        meeting: Meeting,
        reader: User,
        *,
        offset: int = 0,
        through: int | None = None,
        query: str = "",
    ) -> TranscriptPage:
        """A page of the meeting's transcript for a reader who may open the meeting; see :class:`TranscriptPage`.

        *through* (a passage number) makes the page run on to the end of the
        page that holds that passage; an unknown number is ignored. With
        *query* the page holds the passages whose text contains it.
        """
        conversation = await conversations.get(session, meeting.conversation_id)
        query = query.strip()
        filters = conversations.PassageFilters(q=query or None)
        limit = TRANSCRIPT_PAGE_SIZE
        if through is not None and not query:
            index = await self._index_of(session, conversation, reader, through)
            if index is not None and index >= offset:
                limit = (index // TRANSCRIPT_PAGE_SIZE + 1) * TRANSCRIPT_PAGE_SIZE - offset
        limit = min(limit, TRANSCRIPT_MAX_PASSAGES)
        # One passage more in front: whose turn the page starts in.
        start = max(offset - 1, 0)
        rows, total = await _transcripts.list_passages(
            session, conversation, reader, filters, start, limit + (offset - start)
        )
        previous = speaker_key(rows[0]) if offset > 0 and rows else None
        passages = rows[offset - start :]
        end = offset + len(passages)
        return TranscriptPage(
            passages=passages,
            total=total,
            offset=offset,
            next_offset=end if end < total and passages else None,
            previous_speaker=previous,
            query=query,
        )

    async def _index_of(
        self, session: AsyncSession, conversation: conversations.Conversation, reader: User, number: int
    ) -> int | None:
        """Where passage *number* stands in reading order (0-based), or None when the transcript has no such passage."""
        try:
            _rows, from_there = await _transcripts.list_passages(
                session, conversation, reader, conversations.PassageFilters(from_number=number), 0, 1
            )
        except ValidationError:
            return None
        _rows, total = await _transcripts.list_passages(
            session, conversation, reader, conversations.PassageFilters(), 0, 1
        )
        return total - from_there

    async def passages(
        self, session: AsyncSession, meeting: Meeting, reader: User, numbers: tuple[int, ...]
    ) -> TranscriptPage:
        """The passages of *numbers* that exist, in reading order: review mode redraws them after an edit.

        The page knows nothing of its neighbours; the script marks where turns start in the list.
        """
        conversation = await conversations.get(session, meeting.conversation_id)
        wanted = tuple(sorted(set(numbers)))[:REDRAW_LIMIT]
        rows, _count = await _transcripts.list_passages(
            session, conversation, reader, conversations.PassageFilters(numbers=wanted), 0, REDRAW_LIMIT
        )
        return TranscriptPage(passages=rows, total=len(rows), offset=0, next_offset=None, previous_speaker=None)

    async def history(
        self,
        session: AsyncSession,
        meeting: Meeting,
        reader: User,
        passage: int | None = None,
        *,
        offset: int = 0,
        limit: int = HISTORY_PAGE_SIZE,
    ) -> tuple[list[PassageRevisionOut], int]:
        """A page of the transcript's revisions (of passage number *passage* when given), newest first, and the count.

        One count and one page query, whichever page: *offset* counts from the latest change.
        """
        conversation = await conversations.get(session, meeting.conversation_id)
        return await _revisions.list_for_reader(
            session, conversation, reader, passage=passage, offset=offset, limit=limit, newest_first=True
        )

    async def speaker_choices(self, session: AsyncSession, meeting: Meeting, reader: User) -> list[SpeakerOut]:
        """The meeting's speakers for review mode's speaker select, in order of first appearance."""
        conversation = await conversations.get(session, meeting.conversation_id)
        rows, _total = await _speakers.list_for_reader(session, conversation, reader, limit=SPEAKER_CHOICES)
        return rows

    async def form_choices(
        self, session: AsyncSession, project: Project, reader: User, meeting: Meeting | None = None
    ) -> tuple[list[Version], list[Sprint]]:
        """The versions *reader* may pick (shared ones included) that are not closed, the project's sprints
        that are not completed, plus the meeting's own version and sprint."""
        keep_version = meeting.fixed_version_id if meeting is not None else None
        keep_sprint = meeting.sprint_id if meeting is not None else None
        visible = await VersionService().visible_versions(session, project, reader)
        versions = sorted(
            (v for v in visible if v.status != "closed" or v.id == keep_version),
            key=lambda v: (v.effective_date is None, v.effective_date or date.min, v.name),
        )
        sprints = (
            await session.scalars(
                select(Sprint)
                .where(
                    Sprint.project_id == project.id,
                    (Sprint.status != "completed") | (Sprint.id == keep_sprint),
                )
                .order_by(Sprint.start_date.asc().nullslast(), Sprint.name)
            )
        ).all()
        return versions, list(sprints)
