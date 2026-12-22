"""Decision log page writes: record, edit, supersede, and add or remove a link.

Plain forms: a write that succeeds answers 303 to the decision's page with a
notice; a refused one shows its page or form again (422) with the sentence
next to the field it is about, and the text that was typed kept. A stale
edit (someone saved the decision since the form was opened) is said at the
top of the form, with the typed text kept and the form brought up to the
saved version, so saving again replaces that version with the typed one. A
403 for what a field names (a source in a project the writer may not
manage) is said next to that field too.

Every write goes through ``decision_forms`` and so through
``DecisionService`` and ``decision_relations`` with the ``web`` channel:
``manage_decisions`` (403 without it), the "on behalf of" guard, and the
audit. Each runs in a savepoint, so a refused write leaves nothing behind
(recording a decision that supersedes another does both or neither).
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Path, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import inspect as sa_inspect

from specivo.core.database import DB_SESSION
from specivo.services import decision_access, decision_forms
from specivo.services.decision_forms import FormErrors
from specivo.services.decision_views import decisions_out
from specivo.web.deps import ProjectForReader, WebUser, redirect_to
from specivo.web.pages.decision_page_parts import (
    Number,
    decision_for,
    decision_path,
    editing,
    form_context,
    page_context,
    readable,
    render,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.decision import Decision
    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-decisions"], include_in_schema=False)

LinkId = Annotated[int, Path(ge=1, le=2_147_483_647)]


async def _form(request: Request) -> dict[str, str]:
    raw = await request.form()
    return decision_forms.posted({key: value for key, value in raw.items() if isinstance(value, str)})


async def _attempt[T](db: AsyncSession, write: Callable[[], Awaitable[T | FormErrors]]) -> T | FormErrors:
    """Run *write* in a savepoint that is rolled back when it answers with errors."""
    savepoint = await db.begin_nested()
    try:
        result = await write()
    except Exception:
        # A refusal the form has no sentence for: nothing of it stays, and the error page says it. A rollback
        # that fails too (a broken connection) must not hide the original error; the request rolls back anyway.
        with contextlib.suppress(Exception):
            await savepoint.rollback()
        raise
    if isinstance(result, FormErrors):
        await savepoint.rollback()
        # The rollback expires what the savepoint touched (the project's decision counter, the
        # decision); load it again now, because the form re-renders it and async cannot lazy-load.
        for obj in list(db.identity_map.values()):
            if sa_inspect(obj).expired_attributes:
                await db.refresh(obj)
    else:
        await savepoint.commit()
    return result


async def _managed(db: AsyncSession, user: User, project: Project, number: int) -> Decision:
    """The decision a write is about, once *user* may read it and manage decisions (403 otherwise)."""
    decision = await decision_for(db, user, project, number)
    await decision_access.require_manage(db, user, project)
    return decision


@router.post("/projects/{project_key}/decisions/new/", response_class=HTMLResponse)
async def decision_create(request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION):
    """Record a decision, then open its page."""
    await readable(db, user, project)
    await decision_access.require_manage(db, user, project)
    form = await _form(request)
    made = await _attempt(db, lambda: decision_forms.create(db, project, form, user))
    if not isinstance(made, FormErrors):
        return redirect_to(decision_path(project.key, made.number) + "?notice=created", 303)
    context = await form_context(db, user, project, form, made)
    return render(request, "pages/decisions/form.html", context, status_code=422)


@router.post("/projects/{project_key}/decisions/{number}/edit/", response_class=HTMLResponse)
async def decision_update(
    request: Request, user: WebUser, project: ProjectForReader, number: Number, db: AsyncSession = DB_SESSION
):
    """Save the edit form; a conflicting edit shows the form again with the typed text and the conflict."""
    decision = await _managed(db, user, project, number)
    form = await _form(request)
    done = await _attempt(db, lambda: decision_forms.update(db, project, decision, form, user))
    if not isinstance(done, FormErrors):
        return redirect_to(decision_path(project.key, number) + "?notice=saved", 303)
    await db.refresh(decision)
    out = (await decisions_out(db, user, [decision]))[0]
    if done.conflict:
        # Saving again replaces the other person's version with the typed one, instead of conflicting again.
        form = decision_forms.rebased(form, out)
    extra = await editing(db, user, decision, out)
    context = await form_context(db, user, project, form, done, conflict=done.conflict, **extra)
    return render(request, "pages/decisions/form.html", context, status_code=422)


async def _page_again(
    request: Request, db: AsyncSession, user: User, project: Project, decision: Decision, **extra: Any
) -> Response:
    await db.refresh(decision)
    context = await page_context(db, user, project, decision, **extra)
    return render(request, "pages/decisions/decision.html", context, status_code=422)


@router.post("/projects/{project_key}/decisions/{number}/supersede/", response_class=HTMLResponse)
async def decision_supersede(
    request: Request, user: WebUser, project: ProjectForReader, number: Number, db: AsyncSession = DB_SESSION
):
    """Mark this decision superseded by the decision picked in "Supersede with..."."""
    decision = await _managed(db, user, project, number)
    form = await _form(request)
    done = await _attempt(db, lambda: decision_forms.supersede(db, project, decision, form, user))
    if not isinstance(done, FormErrors):
        return redirect_to(decision_path(project.key, number) + "?notice=superseded", 303)
    return await _page_again(request, db, user, project, decision, errors=done, form=form, supersede_open=True)


@router.post("/projects/{project_key}/decisions/{number}/links/", response_class=HTMLResponse)
async def decision_link_add(
    request: Request, user: WebUser, project: ProjectForReader, number: Number, db: AsyncSession = DB_SESSION
):
    """Link the decision to an issue or a wiki page."""
    decision = await _managed(db, user, project, number)
    form = await _form(request)

    async def write() -> bool | FormErrors:
        refused = await decision_forms.add_link(db, project, decision, form, user)
        return FormErrors({"target": refused}) if refused else True

    done = await _attempt(db, write)
    if not isinstance(done, FormErrors):
        return redirect_to(decision_path(project.key, number) + "?notice=linked#sp-decision-links", 303)
    return await _page_again(request, db, user, project, decision, errors=done, form=form)


@router.post("/projects/{project_key}/decisions/{number}/links/{link_id}/remove/", response_class=HTMLResponse)
async def decision_link_remove(
    user: WebUser, project: ProjectForReader, number: Number, link_id: LinkId, db: AsyncSession = DB_SESSION
) -> Response:
    """Remove one link (404 for a link that is not there or whose target the writer may not see)."""
    decision = await _managed(db, user, project, number)
    await decision_forms.remove_link(db, project, decision, link_id, user)
    return redirect_to(decision_path(project.key, number) + "?notice=unlinked#sp-decision-links", 303)
