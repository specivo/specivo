"""What the decision log's page routes and write routes share: paths, rendering and the page contexts.

The routes are :mod:`specivo.web.pages.decisions` (reads) and
:mod:`specivo.web.pages.decision_actions` (writes); both build their pages
from here, so neither imports the other.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Path, Request
from fastapi.responses import Response

from specivo.services import decision_access, decision_detail, decision_forms, decision_pages, evidence_trail
from specivo.services.decision_service import DecisionService
from specivo.web.deps import get_templates

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.decision import Decision
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.decision import DecisionOut

_decisions = DecisionService()

HEADERS = {"Cache-Control": "private, no-store"}
#: A decision number fits int4; a larger number is a 422, not a database error.
Number = Annotated[int, Path(ge=1, le=2_147_483_647)]


def list_path(key: str) -> str:
    return f"/projects/{key}/decisions/"


def decision_path(key: str, number: int) -> str:
    return f"/projects/{key}/decisions/{number}/"


def render(request: Request, template: str, context: dict[str, Any], status_code: int = 200) -> Response:
    response = get_templates().TemplateResponse(request, template, context=context, status_code=status_code)
    response.headers.update(HEADERS)
    return response


def nav(user: User, project: Project) -> dict[str, Any]:
    return {
        "user": user,
        "project": project,
        "active_project": project,
        "active_page": "decisions",
        "decisions_path": list_path(project.key),
        "status_labels": decision_pages.status_labels(),
        "link_type_labels": decision_pages.link_type_labels(),
        "form_statuses": decision_forms.FORM_STATUSES,
    }


async def readable(db: AsyncSession, user: User, project: Project) -> None:
    """Nothing if *user* may read the decisions of *project* (from ``ProjectForReader``); else the project's 404."""
    await decision_access.require_read(db, user, project)


async def decision_for(db: AsyncSession, user: User, project: Project, number: int) -> Decision:
    await readable(db, user, project)
    return await _decisions.get(db, project, number)


async def page_context(db: AsyncSession, user: User, project: Project, decision: Decision, **extra: Any) -> dict:
    """The decision page's context; *extra* carries a notice or the errors of a refused write."""
    view = await decision_detail.decision_page(db, user, project, decision)
    return {
        **nav(user, project),
        "view": view,
        "decision": view.row,
        "known_issue_refs": view.known_issue_refs,
        "wiki_link_keys": view.wiki_link_keys,
        "can_manage": await decision_access.can_manage(db, user, project.id),
        "has_trail": await evidence_trail.decision_has_trail(db, user, decision),
        "errors": {},
        "form": {},
        "notice": "",
        **extra,
    }


async def form_context(
    db: AsyncSession, user: User, project: Project, form: dict[str, str], errors: dict[str, str], **extra: Any
) -> dict:
    """The new or edit form's context: the values, the errors, and what the source names."""
    supersedes = decision_forms.number_of(form.get("supersedes", ""))
    named = await decision_detail.neighbours(db, project, [supersedes] if supersedes else [])
    return {
        **nav(user, project),
        "form": form,
        "errors": errors,
        "source_info": await decision_forms.describe_source(db, user, form.get("source", "")),
        "relates_info": await decision_forms.describe_source(db, user, form.get("relates", "")),
        "supersedes_info": named.get(supersedes) if supersedes else None,
        **extra,
    }


async def editing(db: AsyncSession, user: User, decision: Decision, out: DecisionOut) -> dict[str, Any]:
    """What the edit form adds for *decision* (*out*: as *user* sees it): its row and whether its source is locked."""
    hidden = await decision_forms.has_hidden_source(db, user, decision)
    return {"editing": decision_pages.row_of(out), "hidden_source": hidden}
