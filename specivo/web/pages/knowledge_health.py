"""The knowledge-health report, its row actions and the wiki review banner."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.schemas.decision import DecisionUpdate
from specivo.schemas.knowledge_health import DismissIn, KnowledgeHealthConfig
from specivo.schemas.project import ProjectUpdate
from specivo.services import decision_access, knowledge_health_report
from specivo.services.decision_service import DecisionService
from specivo.services.entity_link_service import resolve_root
from specivo.services.entity_link_types import DECISION, WIKI_PAGE, wiki_ref
from specivo.services.issue_service import IssueService
from specivo.services.knowledge_health import (
    MAX_FINDINGS_PER_RULE,
    RuleContext,
    all_rules,
    get_rule,
    settings_of,
    subject_type,
)
from specivo.services.knowledge_health_access import reader_access
from specivo.services.knowledge_health_rules import STALE_PAGE
from specivo.services.permission_service import Permission, check_module_permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.typed_link_service import link_documentation
from specivo.web import knowledge_health_content as content
from specivo.web.deps import ProjectForReader, WebUser, get_templates, redirect_to
from specivo.web.pagination import LIST_PAGING, Paging

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(include_in_schema=False)
_PATH = "/projects/{project_key}/knowledge-health/"
_RESULTS = "sp-knowledge-health-results"
_HEADERS = {"Cache-Control": "private, no-store", "Vary": "HX-Request, HX-Target, HX-History-Restore-Request"}


@dataclass(frozen=True)
class ReportQuery:
    rule: str
    show_dismissed: bool
    paging: Paging

    def params(self, *, rule: str | None = None, show_dismissed: bool | None = None) -> str:
        shown = self.show_dismissed if show_dismissed is None else show_dismissed
        values = [("rule", rule or self.rule)]
        if shown:
            values.append(("show_dismissed", "true"))
        return urlencode(values)


def query(
    rule: str = Query(STALE_PAGE, max_length=50),
    show_dismissed: bool = Query(False),
    paging: Paging = Depends(LIST_PAGING),
) -> ReportQuery:
    return ReportQuery(get_rule(rule).name, show_dismissed, paging)


ReportParams = Annotated[ReportQuery, Depends(query)]


async def _report_context(db: AsyncSession, user: User, project: Project, options: ReportQuery) -> dict:
    rules = all_rules()
    report = await knowledge_health_report.report(
        db, user, project, limit=len(rules) * MAX_FINDINGS_PER_RULE, include_dismissed=options.show_dismissed
    )
    selected = [item for item in report.items if item.finding.rule == options.rule]
    paging = options.paging
    page = selected[paging.offset : paging.offset + paging.limit]
    rule = get_rule(options.rule)
    permission_of = {
        kind: rule.dismiss_permission or subject_type(kind).dismiss_permission for kind in rule.subject_types
    }
    permissions = {permission_of[item.finding.subject_type] for item in page}
    can_dismiss = {
        permission for permission in permissions if await check_module_permission(db, user, project.id, permission)
    }
    rows = [
        {
            "reported": item,
            "url": content.finding_url(project.key, item.finding),
            "reason": content.reason(item.finding, user.timezone),
            "can_act": permission_of[item.finding.subject_type] in can_dismiss,
        }
        for item in page
    ]
    return {
        "user": user,
        "project": project,
        "active_project": project,
        "active_page": "knowledge_health",
        "rule_labels": content.labels(),
        "report": report,
        "options": options,
        "rows": rows,
        "total": len(selected),
        "report_path": _PATH.format(project_key=project.key),
    }


@router.get(_PATH, response_class=HTMLResponse)
async def page(
    request: Request,
    project: ProjectForReader,
    user: WebUser,
    options: ReportParams,
    db: AsyncSession = DB_SESSION,
) -> Response:
    await decision_access.project_for_reader(db, user, project.key)
    ctx = await _report_context(db, user, project, options)
    partial = request.headers.get("HX-Target") == _RESULTS and not request.headers.get("HX-History-Restore-Request")
    template = "pages/knowledge/_health_results.html" if partial else "pages/knowledge/health.html"
    return get_templates().TemplateResponse(request, template, ctx, headers=_HEADERS)


async def _link_page(db: AsyncSession, user: User, project: Project, ref: str, page_ref: str, request: Request) -> None:
    issue = await IssueService().get_by_display_key(db, ref, user=user)
    if issue.project_id != project.id:
        raise NotFoundError(_("Issue not found"))
    await link_documentation(db, user, issue, page_ref, request)


async def _no_implementation(db: AsyncSession, user: User, project: Project, ref: str) -> None:
    key = await resolve_root(db, user, ref)
    if key[0] != DECISION:
        raise NotFoundError(_("Decision not found"))
    service = DecisionService()
    number = int(ref.rsplit("/", 1)[-1])
    decision = await service.get(db, project, number)
    if decision.id != key[1]:
        raise NotFoundError(_("Decision not found"))
    data = DecisionUpdate(lock_version=decision.lock_version, needs_implementation=False)
    await service.update(db, project, decision, data, user, channel="web")


@router.post(_PATH, response_class=HTMLResponse)
async def action(
    request: Request,
    project: ProjectForReader,
    user: WebUser,
    options: ReportParams,
    db: AsyncSession = DB_SESSION,
) -> Response:
    await decision_access.project_for_reader(db, user, project.key)
    form = await request.form()
    op = form.get("op")
    try:
        data = DismissIn.model_validate(
            {"rule": options.rule, "subject_ref": form.get("subject_ref"), "reason": form.get("reason")}
        )
        async with db.begin_nested():
            if op == "dismiss":
                await knowledge_health_report.dismiss(db, user, project, data.rule, data.subject_ref, data.reason)
            elif op == "link" and data.rule == "resolved_without_docs":
                await _link_page(db, user, project, data.subject_ref, str(form.get("page_ref") or "")[:300], request)
            elif op == "no_implementation" and data.rule == "decision_without_issue":
                await _no_implementation(db, user, project, data.subject_ref)
            else:
                return HTMLResponse(status_code=400)
    except ValidationError:
        return HTMLResponse(status_code=422)
    except AppError as exc:
        ctx = await _report_context(db, user, project, options)
        ctx["action_error"] = exc.message
        return get_templates().TemplateResponse(request, "pages/knowledge/_health_results.html", ctx, headers=_HEADERS)
    url = options.paging.href(_PATH.format(project_key=project.key), options.params())
    return redirect_to(url, 303)


async def stale_banner(db: AsyncSession, project: Project, user: User, page_id: int, *, can_manage: bool) -> str | None:
    if not can_manage:
        return None
    access = await reader_access(db, user, project)
    ctx = RuleContext(db, access, settings_of(project), utcnow(), subject_type=WIKI_PAGE, subject_id=page_id)
    row = await knowledge_health_report.subject_finding(ctx, STALE_PAGE)
    return content.reason(row.finding, user.timezone) if row is not None and not row.dismissed else None


@router.post(_PATH + "review-page/", response_class=HTMLResponse)
async def review_page(
    request: Request, project: ProjectForReader, user: WebUser, db: AsyncSession = DB_SESSION
) -> Response:
    await decision_access.project_for_reader(db, user, project.key)
    form = await request.form()
    slug = str(form.get("slug") or "")[:255]
    await knowledge_health_report.dismiss(db, user, project, STALE_PAGE, wiki_ref(project.key, slug))
    return HTMLResponse("", headers=_HEADERS)


@router.post("/projects/{project_key}/settings/knowledge-health/", response_class=HTMLResponse)
async def save_settings(
    request: Request, project: ProjectForReader, user: WebUser, db: AsyncSession = DB_SESSION
) -> Response:
    if not await check_permission(user, project.id, Permission.MANAGE_PROJECT, db):
        raise PermissionDeniedError(_("You do not have permission to manage this project"))
    form = await request.form()
    try:
        config = KnowledgeHealthConfig.model_validate(
            {
                "stale_page": {"grace_days": form.get("stale_grace_days")},
                "resolved_without_docs": {
                    "trackers": [
                        name.strip() for name in str(form.get("docs_trackers") or "").split(",") if name.strip()
                    ],
                    "closed_within_days": form.get("docs_closed_days"),
                },
                "decision_without_issue": {"older_than_days": form.get("decision_days")},
                "action_item_without_issue": {"older_than_days": form.get("action_item_days")},
            }
        )
    except ValidationError:
        context = {"project": project, "knowledge_health": settings_of(project), "knowledge_settings_error": True}
    else:
        await ProjectService().update(db, project, ProjectUpdate(knowledge_health=config), actor=user, request=request)
        context = {"project": project, "knowledge_health": config, "knowledge_settings_saved": True}
    return get_templates().TemplateResponse(request, "pages/knowledge/_health_settings.html", context, headers=_HEADERS)
