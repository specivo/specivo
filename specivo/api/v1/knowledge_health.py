"""Knowledge health report API: a project's findings by rule, and dismissing them.

- ``GET /projects/{key}/knowledge-report/``: the findings you may see, by
  rule (``rules``, repeatable; all by default), a page of them (``offset``,
  ``limit``) and the counts per rule (``totals``, ``dismissed``).
  ``include_dismissed=true`` lists the dismissed findings too.
- ``POST /projects/{key}/knowledge-report/dismissals/``: dismiss a current
  finding (``rule``, ``subject_ref``, ``reason``) until its facts change.
- ``DELETE /projects/{key}/knowledge-report/dismissals/{id}/``: show it again.

Reading needs ``view_issues`` or ``view_wiki`` in the project; a project you
may not read answers 404 like a missing one. Dismissing needs ``edit_issues``
(issue findings), ``manage_wiki`` (page findings) or ``manage_decisions``
(decision findings), 403 without it. See
``specivo.services.knowledge_health_report``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.knowledge_health import (
    DismissalOut,
    DismissedOut,
    DismissIn,
    FindingOut,
    KnowledgeReportOut,
)
from specivo.services import decision_access, knowledge_health_report
from specivo.services.knowledge_health_report import ReportedFinding

router = APIRouter(tags=["knowledge-health"])

_BASE = "/projects/{project_key}/knowledge-report"


def finding_out(reported: ReportedFinding) -> FindingOut:
    """The JSON of one reported finding."""
    finding, dismissal = reported.finding, reported.dismissal
    return FindingOut(
        rule=finding.rule,
        subject_ref=finding.subject_ref,
        subject_type=finding.subject_type,
        title=finding.title,
        reason=finding.reason,
        facts=finding.facts,
        detected_at=finding.detected_at,
        fingerprint=reported.fingerprint,
        dismissal=None
        if dismissal is None
        else DismissalOut(
            id=dismissal.id,
            dismissed_by=dismissal.dismissed_by,
            created_at=dismissal.created_at,
            reason=dismissal.reason,
            current=reported.dismissed,
        ),
    )


#: The most ``rules`` one request names (there are fewer rules; a longer list is a mistake or abuse).
MAX_RULES = 20


@router.get(f"{_BASE}/", response_model=KnowledgeReportOut)
async def knowledge_report(
    project_key: str,
    rules: list[str] | None = Query(
        None, max_length=MAX_RULES, description="Rules to run (repeatable); all of them when omitted"
    ),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    include_dismissed: bool = Query(False, description="List dismissed findings too"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> KnowledgeReportOut:
    """The project's knowledge health findings you may see, by rule; see the module docstring."""
    project = await decision_access.project_for_reader(db, current_user, project_key)
    result = await knowledge_health_report.report(
        db, current_user, project, rules=rules, offset=offset, limit=limit, include_dismissed=include_dismissed
    )
    return KnowledgeReportOut(
        total_count=result.total_count,
        offset=offset,
        limit=limit,
        rules=result.rules,
        totals=result.totals,
        dismissed=result.dismissed,
        truncated=result.truncated,
        timed_out=result.timed_out,
        items=[finding_out(item) for item in result.items],
    )


@router.post(f"{_BASE}/dismissals/", response_model=DismissedOut, status_code=status.HTTP_201_CREATED)
async def dismiss_finding(
    project_key: str,
    data: DismissIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> DismissedOut:
    """Dismiss a current finding until its facts change (or renew the dismissal of one that came back)."""
    project = await decision_access.project_for_reader(db, current_user, project_key)
    row, finding = await knowledge_health_report.dismiss(
        db, current_user, project, data.rule, data.subject_ref, data.reason
    )
    return DismissedOut(
        id=row.id,
        rule=row.rule,
        subject_ref=finding.subject_ref,
        fingerprint=row.fingerprint,
        reason=row.reason,
        created_at=row.created_at,
    )


@router.delete(f"{_BASE}/dismissals/{{dismissal_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def remove_dismissal(
    project_key: str,
    dismissal_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Remove a dismissal: its finding is shown again while it still holds."""
    project = await decision_access.project_for_reader(db, current_user, project_key)
    await knowledge_health_report.remove_dismissal(db, current_user, project, dismissal_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
