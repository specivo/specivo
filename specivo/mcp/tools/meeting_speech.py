"""MCP tool of the ``meetings`` toolset for the speech service: start a job, read the jobs.

``status`` finds the meeting as the REST route does (``view_meetings``) and
prints whether a transcription or a conversion may start, then the jobs (the
service's host, models, warnings and delivery notes only for a reader with
``manage_meetings``, and an agent's person, as ``job_status.status`` gives them).
``transcribe`` and ``convert`` start one through the same service as
``POST .../speech/transcribe/`` (``speech.meeting_jobs.submit``): the agent and
the person it works for both need ``manage_meetings``, and both are recorded
on the job (and on the passages its transcript brings). No transcript text is
ever printed here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.mcp.tools._common import _log_tool
from specivo.mcp.tools.meeting_common import open_meeting
from specivo.mcp.untrusted import one_line
from specivo.models.speech_job import KIND_CONVERT, KIND_TRANSCRIBE
from specivo.services.meeting_service import principal_details
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent
from specivo.services.speech import job_status, meeting_jobs

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.schemas.speech_jobs import SpeechAvailabilityOut, SpeechJobOut

SPEECH_OPS: tuple[str, ...] = ("status", "transcribe", "convert")
_KINDS = {"transcribe": KIND_TRANSCRIBE, "convert": KIND_CONVERT}


def _job_line(job: SpeechJobOut) -> str:
    parts = [f"#{job.id} {job.kind} {job.status}"]
    if job.result:
        parts.append(f"result={job.result}")
    if job.error_code:
        parts.append(f"error={one_line(job.error_code)}")
    parts.append(f"delivery={job.delivery}" + (f" ({job.delivery_note})" if job.delivery_note else ""))
    if job.pending_expires_at:
        parts.append(f"import by {job.pending_expires_at:%Y-%m-%d %H:%M} UTC (in the meeting page or REST)")
    if job.models:
        parts.append("models: " + "; ".join(one_line(model) for model in job.models))
    if job.warnings:
        parts.append(f"{len(job.warnings)} service warning(s)")
    return " | ".join(parts)


def _availability_line(available: SpeechAvailabilityOut) -> str:
    can = [kind for kind, ok in (("transcribe", available.transcribe), ("convert", available.convert)) if ok]
    line = "Can start: " + (", ".join(can) if can else "nothing")
    if available.reason:
        line += f" (reason: {available.reason})"
    if available.restricted:
        line += ". Restricted meeting: a person must send it from the browser"
        if available.service_host:  # only for a reader who manages meetings (job_status.sees_service_details)
            line += f" (audio goes to {available.service_host})"
    return line


async def _meeting_speech(session: AsyncSession, user: User, ref: str, op: str) -> str:
    """Run one op of ``specivo_meeting_speech``; see the module docstring."""
    if op not in SPEECH_OPS:
        raise ValueError(f"op must be one of {', '.join(SPEECH_OPS)}")
    permission = Permission.VIEW_MEETINGS if op == "status" else Permission.MANAGE_MEETINGS
    parsed, project, meeting = await open_meeting(session, user, ref, permission)
    if op == "status":
        status = await job_status.status(session, project, meeting, user)
        lines = [f"Speech for {parsed.text}", _availability_line(status.availability)]
        lines += [_job_line(job) for job in status.jobs] or ["No speech jobs yet."]
        return "\n".join(lines)
    job = await meeting_jobs.submit(session, project, meeting, user, _KINDS[op])
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "meeting_speech",
        {"ref": parsed.text, "op": op, "job_id": job.id, **principal_details(user)},
        project_id=project.id,
    )
    await session.commit()
    return (
        f"Started {op} job #{job.id} for {parsed.text}: the recording goes to the speech service. "
        "Check it with op='status'; whoever asked is notified when it ends."
    )
