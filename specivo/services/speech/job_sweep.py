"""The sweep of the meeting speech jobs (beat ``sweep-speech-jobs``, every ten minutes).

1. **Lost uploads.** A job still ``queued`` with no service job, whose send's
   claim (``next_send_at``) ran out or that no send claimed 35 minutes after
   its submit, lost its ``send_speech_job`` message (a broker down at the
   commit, a worker killed): it is queued again. A recording still being
   probed is skipped (its send keeps its own chain of tries). A send that
   finds another's claim stops, so a job has one chain; the upload and the
   job carry idempotency keys besides.
2. **Clean-up at the service** still due after a job ended
   (``job_cleanup.clean``).
3. **Jobs of deleted meetings** (the row outlives its meeting): an open one
   is failed (``meeting_deleted``), a waiting transcript dropped, and the
   clean-up deletes what the service holds.
4. **Pending imports** past their seven days are dropped
   (``pending_imports.expire``), and those of meetings redacted since
   (``pending_imports.drop_redacted``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select

from specivo.models.meeting import Meeting
from specivo.models.speech_job import OPEN_STATUSES, RESULT_EXPIRED, RESULT_PENDING, STATUS_QUEUED, SpeechJob
from specivo.services.speech import job_cleanup, job_runner, pending_imports

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: A queued job never claimed by a send is sent again this long after its submit (the send's own claim,
#: ``next_send_at``, decides otherwise).
RESEND_AFTER = job_runner.SEND_CLAIM
RESEND_PER_RUN = 50
ORPHANS_PER_RUN = 200


@dataclass(slots=True)
class SweepReport:
    resent: int = 0
    cleaned: int = 0
    expired: int = 0
    orphaned: int = 0

    @property
    def total(self) -> int:
        return self.resent + self.cleaned + self.expired + self.orphaned


async def lost_uploads(session: AsyncSession, now: datetime) -> list[int]:
    """Queued jobs whose send died or never came: not claimed (or their claim ran out), recording checked."""
    due = func.coalesce(SpeechJob.next_send_at, SpeechJob.submitted_at + RESEND_AFTER) <= now
    rows = await session.scalars(
        select(SpeechJob.id)
        .join(Meeting, Meeting.id == SpeechJob.meeting_id)
        .where(
            SpeechJob.status == STATUS_QUEUED,
            SpeechJob.service_job_id.is_(None),
            due,
            # A recording still being probed has its own chain of tries (``job_runner.send``).
            Meeting.media_probe_status.is_distinct_from("pending"),
        )
        .order_by(SpeechJob.submitted_at)
        .limit(RESEND_PER_RUN)
    )
    return list(rows.all())


async def end_orphans(session: AsyncSession) -> int:
    """Fail the open jobs of deleted meetings and drop their waiting transcripts; how many rows changed."""
    rows = await session.scalars(
        select(SpeechJob)
        .where(
            SpeechJob.meeting_id.is_(None),
            or_(SpeechJob.status.in_(OPEN_STATUSES), SpeechJob.result == RESULT_PENDING),
        )
        .with_for_update(skip_locked=True)
        .limit(ORPHANS_PER_RUN)
    )
    changed = 0
    for job in rows.all():
        if job.is_open:
            await job_runner.fail(session, job, "meeting_deleted", "The meeting was deleted.")
        else:
            job.result, job.pending_content, job.pending_expires_at = RESULT_EXPIRED, None, None
        changed += 1
    await session.flush()
    return changed


async def sweep(session: AsyncSession, now: datetime) -> SweepReport:
    """One run (see the module docstring)."""
    report = SweepReport()
    report.expired = await pending_imports.expire(session, now) + await pending_imports.drop_redacted(session)
    report.orphaned = await end_orphans(session)
    lost = await lost_uploads(session, now)
    due = await job_cleanup.due_ids(session)
    await session.commit()
    report.resent = job_runner.queue_send(lost)
    for job_id in due:
        if await job_cleanup.clean(session, job_id) == "done":
            report.cleaned += 1
    return report
