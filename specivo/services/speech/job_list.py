"""The instance's speech jobs as the administration page lists them: what was sent, never what came back.

Only a global administrator reaches this (the page checks it). A row names
the project, the meeting by its ref, the kind, the status and result, the
size and duration of the recording sent, the service's error code and who
asked. It never carries transcript text, the service's error message,
warnings or models (they can echo what was said). A meeting's title is shown
only for a meeting every project member may open, or one the administrator
takes part in: of a restricted meeting the row gives the ref alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Select, func, select

from specivo.models.meeting import VISIBILITY_PARTICIPANTS, Meeting, MeetingParticipant
from specivo.models.project import Project
from specivo.models.speech_job import STATUSES, SpeechJob
from specivo.models.user import User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: Rows per page of the list.
PAGE_SIZE = 25


@dataclass(frozen=True, slots=True)
class JobFilter:
    """The list's filters: a status of :data:`~specivo.models.speech_job.STATUSES` and a project, or none."""

    status: str | None = None
    project_id: int | None = None

    def __post_init__(self) -> None:
        if self.status is not None and self.status not in STATUSES:
            raise ValueError(f"unknown speech job status {self.status!r}")


@dataclass(frozen=True, slots=True)
class JobRow:
    """One job, without content (see the module docstring)."""

    id: int
    kind: str
    status: str
    result: str | None
    submitted_at: datetime
    finished_at: datetime | None
    project_key: str | None
    project_name: str | None
    meeting_number: int | None
    #: None for a restricted meeting the administrator does not take part in, or a deleted meeting.
    meeting_title: str | None
    restricted: bool
    size_bytes: int | None
    duration_ms: int | None
    error_code: str | None
    requester_name: str | None
    automatic: bool

    @property
    def meeting_ref(self) -> str | None:
        if self.project_key is None or self.meeting_number is None:
            return None
        return f"{self.project_key}-M{self.meeting_number}"


def _filtered[*Ts](query: Select[*Ts], wanted: JobFilter) -> Select[*Ts]:
    hidden = select(Project.id).where(Project.deleting_at.is_not(None))
    query = query.where((SpeechJob.project_id.is_(None)) | SpeechJob.project_id.not_in(hidden))
    if wanted.status is not None:
        query = query.where(SpeechJob.status == wanted.status)
    if wanted.project_id is not None:
        query = query.where(SpeechJob.project_id == wanted.project_id)
    return query


async def _taking_part(session: AsyncSession, user_id: int, meeting_ids: set[int]) -> set[int]:
    if not meeting_ids:
        return set()
    rows = await session.scalars(
        select(MeetingParticipant.meeting_id).where(
            MeetingParticipant.user_id == user_id, MeetingParticipant.meeting_id.in_(meeting_ids)
        )
    )
    return set(rows.all())


async def instance_jobs(
    session: AsyncSession, admin: User, wanted: JobFilter, *, offset: int = 0, limit: int = PAGE_SIZE
) -> tuple[list[JobRow], int]:
    """A page of the instance's jobs, newest first, and how many match *wanted*."""
    total = int(await session.scalar(_filtered(select(func.count(SpeechJob.id)), wanted)) or 0)
    query = (
        select(SpeechJob, Project.key, Project.name, Meeting.number, Meeting.title, Meeting.visibility, User)
        .outerjoin(Project, Project.id == SpeechJob.project_id)
        .outerjoin(Meeting, Meeting.id == SpeechJob.meeting_id)
        .outerjoin(User, User.id == SpeechJob.created_by_id)
        .order_by(SpeechJob.id.desc())
        .offset(offset)
        .limit(limit)
    )
    rows = (await session.execute(_filtered(query, wanted))).all()
    restricted_ids = {row[0].meeting_id for row in rows if row[5] == VISIBILITY_PARTICIPANTS and row[0].meeting_id}
    taking_part = await _taking_part(session, admin.id, restricted_ids)
    out: list[JobRow] = []
    for job, key, name, number, title, visibility, requester in rows:
        restricted = visibility == VISIBILITY_PARTICIPANTS
        shown_title = title if title is not None and (not restricted or job.meeting_id in taking_part) else None
        out.append(
            JobRow(
                id=job.id,
                kind=job.kind,
                status=job.status,
                result=job.result,
                submitted_at=job.submitted_at,
                finished_at=job.finished_at,
                project_key=key,
                project_name=name,
                meeting_number=number,
                meeting_title=shown_title,
                restricted=restricted,
                size_bytes=job.media_size_bytes,
                duration_ms=job.media_duration_ms,
                error_code=job.error_code,
                requester_name=requester.display_name if requester is not None else None,
                automatic=job.automatic,
            )
        )
    return out, total
