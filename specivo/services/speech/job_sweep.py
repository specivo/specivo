"""The sweep of the meeting speech jobs (beat ``sweep-speech-jobs``, every ten minutes).

1. **Lost uploads.** A job still ``queued`` with no service job some minutes
   after its submit lost its ``send_speech_job`` message (a broker down at
   the commit): it is queued again. The upload and the job carry idempotency
   keys, so a send that was only slow makes no second copy.
2. **Clean-up at the service** still due after a job ended
   (``job_cleanup.clean``).
3. **Pending imports** past their seven days are dropped
   (``pending_imports.expire``), and those of meetings redacted since
   (``pending_imports.drop_redacted``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.speech_job import STATUS_QUEUED, SpeechJob
from specivo.services.speech import job_cleanup, job_runner, pending_imports

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: A queued job not yet at the service after this long is sent again.
RESEND_AFTER = timedelta(minutes=10)
RESEND_PER_RUN = 50


@dataclass(slots=True)
class SweepReport:
    resent: int = 0
    cleaned: int = 0
    expired: int = 0

    @property
    def total(self) -> int:
        return self.resent + self.cleaned + self.expired


async def lost_uploads(session: AsyncSession, now: datetime) -> list[int]:
    rows = await session.scalars(
        select(SpeechJob.id)
        .where(
            SpeechJob.status == STATUS_QUEUED,
            SpeechJob.service_job_id.is_(None),
            SpeechJob.submitted_at <= now - RESEND_AFTER,
        )
        .order_by(SpeechJob.submitted_at)
        .limit(RESEND_PER_RUN)
    )
    return list(rows.all())


async def sweep(session: AsyncSession, now: datetime) -> SweepReport:
    """One run (see the module docstring)."""
    report = SweepReport()
    report.expired = await pending_imports.expire(session, now) + await pending_imports.drop_redacted(session)
    lost = await lost_uploads(session, now)
    due = await job_cleanup.due_ids(session)
    await session.commit()
    report.resent = job_runner.queue_send(lost)
    for job_id in due:
        if await job_cleanup.clean(session, job_id) == "done":
            report.cleaned += 1
    return report
