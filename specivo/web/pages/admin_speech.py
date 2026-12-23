"""Administration → Integrations → Speech service: the connection, its checks and webhook, the instance's jobs.

- ``GET /admin/integrations/speech/``: the page. The connection form (the
  key field is write-only: it is never filled, its placeholder says whether a
  key is stored), the last check with the capabilities and processing policy,
  the webhook's status, and the jobs of the instance (filters ``status`` and
  ``project``, a key) without content (``services.speech.job_list``).
- ``POST /admin/integrations/speech/``: save the form through
  ``SpeechConnectionService.save``, the admin REST route's service (URL rules,
  the capabilities check, the webhook registration, the audit). A refusal
  answers the page again (422) with the message next to its field, and the
  fields as typed, the key excepted.
- ``POST /admin/integrations/speech/check/``: Test connection.
- ``POST /admin/integrations/speech/webhook/``: Register again (a new secret).

Global administrators only, signed in (CSRF-checked like every form). Each
successful post goes back to the page with a notice.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.project import Project
from specivo.models.speech_connection import RECEIVER_MODES
from specivo.models.speech_job import STATUSES
from specivo.models.user import User
from specivo.services.speech import job_list
from specivo.services.speech.connection import ConnectionPatch, SpeechConnectionService, describe, get_connection
from specivo.services.speech.meeting_jobs import processing_of
from specivo.web.deps import get_templates, redirect_to
from specivo.web.pages.admin import require_admin
from specivo.web.pagination import LIST_PAGING, Paging
from specivo.web.speech_view import kind_label, processing_label

router = APIRouter(tags=["web-admin"], include_in_schema=False)

PAGE = "/admin/integrations/speech/"
_service = SpeechConnectionService()
_HEADERS = {"Cache-Control": "private, no-store"}
_NOTICES = frozenset({"saved", "checked", "registered"})


@dataclass(slots=True)
class _Form:
    """The connection form as posted (never the key), or as stored."""

    base_url: str = ""
    receiver_mode: str = ""
    enabled: bool = False
    errors: dict[str, str] = field(default_factory=dict)
    problem: str = ""
    service_error: dict[str, Any] | None = None
    #: The fields come from a post (shown as typed); else from the stored connection.
    posted: bool = False


@dataclass(slots=True)
class _Jobs:
    status: str
    project: str
    project_problem: str = ""


def _status_labels() -> dict[str, str]:
    return {
        "queued": _("Waiting to start"),
        "running": _("Running"),
        "succeeded": _("Done"),
        "failed": _("Failed"),
        "cancelled": _("Cancelled"),
    }


def _result_labels() -> dict[str, str]:
    return {
        "imported": _("imported"),
        "pending": _("waits for an import"),
        "expired": _("not imported in time"),
        "stored": _("copy stored"),
        "discarded": _("copy discarded"),
    }


async def _project_id(db: AsyncSession, jobs: _Jobs) -> int | None:
    if not jobs.project:
        return None
    found = await db.scalar(select(Project.id).where(Project.key == jobs.project.upper()))
    if found is None:
        jobs.project_problem = _("No project has this key.")
    return found


async def _jobs_context(db: AsyncSession, admin: User, jobs: _Jobs, paging: Paging) -> dict[str, Any]:
    project_id = await _project_id(db, jobs)
    if jobs.project_problem:
        rows: list[job_list.JobRow] = []
        total = 0
    else:
        wanted = job_list.JobFilter(status=jobs.status or None, project_id=project_id)
        rows, total = await job_list.instance_jobs(db, admin, wanted, offset=paging.offset, limit=paging.limit)
    query = [(name, value) for name, value in (("status", jobs.status), ("project", jobs.project)) if value]
    chip = None
    if jobs.project and not jobs.project_problem:
        clear = PAGE + ("?" + urlencode({"status": jobs.status}) if jobs.status else "")
        chip = {"value": jobs.project.upper(), "label": jobs.project.upper(), "clear_url": clear + "#speech-jobs"}
    return {
        "jobs": rows,
        "jobs_total": total,
        "jobs_filter": jobs,
        "jobs_paging": paging,
        "jobs_query": urlencode(query),
        "project_chip": chip,
        "job_statuses": list(STATUSES),
        "status_labels": _status_labels(),
        "result_labels": _result_labels(),
        "kind_label": kind_label,
    }


async def _render(
    request: Request,
    db: AsyncSession,
    user: User,
    *,
    form: _Form | None = None,
    jobs: _Jobs | None = None,
    paging: Paging | None = None,
    notice: str = "",
    status_code: int = 200,
) -> Response:
    row = await get_connection(db)
    connection = describe(row)
    shown = form or _Form()
    if not shown.posted:
        shown.base_url = connection["base_url"] or ""
        shown.receiver_mode = connection["receiver_mode"]
        shown.enabled = connection["enabled"]
    context = {
        "user": user,
        "active_page": "admin",
        "connection": connection,
        "form": shown,
        "receiver_modes": list(RECEIVER_MODES),
        "processing": processing_label(processing_of(row)) if connection["capabilities"] else "",
        "notice": notice if notice in _NOTICES else "",
        **await _jobs_context(db, user, jobs or _Jobs("", ""), paging or Paging()),
    }
    response = get_templates().TemplateResponse(
        request, "pages/admin/speech.html", context=context, status_code=status_code
    )
    response.headers.update(_HEADERS)
    return response


@router.get(PAGE, response_class=HTMLResponse)
async def speech_page(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    notice: str = Query("", max_length=20),
    status: str = Query("", max_length=20),
    project: str = Query("", max_length=100),
    paging: Paging = Depends(LIST_PAGING),
) -> Response:
    """The speech service page; an unknown status filter shows every job."""
    jobs = _Jobs(status if status in STATUSES else "", project.strip())
    return await _render(request, db, user, jobs=jobs, paging=paging, notice=notice)


async def _forget(db: AsyncSession, user: User) -> None:
    """Roll back what a refused post may have flushed, and load the signed-in user again for the page."""
    await db.rollback()
    await db.refresh(user)


def _refused(form: _Form, exc: AppError) -> _Form:
    if exc.field:
        form.errors[exc.field] = exc.message
    else:
        form.problem = exc.message
        service = (exc.details or {}).get("service")
        form.service_error = service if isinstance(service, dict) else None
    return form


def _patch(data: Any) -> tuple[ConnectionPatch, _Form]:
    """The save the posted form asks for: an empty key field keeps the stored key; "remove" removes it."""
    base_url = str(data.get("base_url") or "").strip()
    key = str(data.get("api_key") or "")
    mode = str(data.get("receiver_mode") or "")
    enabled = data.get("enabled") == "1"
    api_key: str | None = key if key.strip() else None
    if api_key is None and data.get("remove_key") == "1":
        api_key = ""
    patch = ConnectionPatch(base_url=base_url, api_key=api_key, receiver_mode=mode or None, enabled=enabled)
    return patch, _Form(base_url=base_url, receiver_mode=mode, enabled=enabled, posted=True)


@router.post(PAGE, response_model=None)
async def speech_save(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Save the connection (checked with the service first); the page with the problem when it is refused."""
    patch, form = _patch(await request.form())
    try:
        await _service.commit(db, await _service.save(db, patch, user, request))
    except AppError as exc:
        await _forget(db, user)
        return await _render(request, db, user, form=_refused(form, exc), status_code=422)
    return redirect_to(PAGE + "?notice=saved", 303)


@router.post(PAGE + "check/", response_model=None)
async def speech_check(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Test connection: ask the service for its capabilities now (the result is the page's last check)."""
    try:
        await _service.commit(db, await _service.check(db))
    except AppError as exc:
        await _forget(db, user)
        return await _render(request, db, user, form=_refused(_Form(), exc), status_code=exc.status_code)
    return redirect_to(PAGE + "?notice=checked", 303)


@router.post(PAGE + "webhook/", response_model=None)
async def speech_reregister(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Register the webhook again with a new signing secret; the old endpoint is deleted."""
    try:
        await _service.commit(db, await _service.reregister_webhook(db, user, request))
    except AppError as exc:
        await _forget(db, user)
        return await _render(request, db, user, form=_refused(_Form(), exc), status_code=exc.status_code)
    return redirect_to(PAGE + "?notice=registered", 303)
