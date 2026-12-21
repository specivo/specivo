"""Glossary page writes: create and edit a concept, its aliases, Reject on a mention, promote, merge, archive.

- Plain forms (create, edit, archive, restore) answer 303 to the page that
  shows the result, or the form again with its errors (422).
- htmx forms (aliases, Reject, Promote, Merge) answer the part of the page
  they change, always 200 so htmx swaps it: a refusal is said inside that
  part, next to the control, never as an error page. A merge answers the
  concept that remains and pushes its URL (``HX-Push-Url``).

Every write goes through the glossary services with the ``web`` channel,
which check ``manage_glossary`` (403 without it) and audit; Reject goes
through ``link_review.review``, the same checks as the issue's Links block.
A write runs in a savepoint, so a refusal leaves nothing of it behind.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError as PydanticValidationError

from specivo.core.app_url import prefixed
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.concept import ConceptMention
from specivo.schemas.glossary import AliasIn, GlossaryConceptCreate, GlossaryConceptUpdate
from specivo.services import glossary_access, glossary_merge, glossary_pages
from specivo.services.glossary_service import CHANNEL_WEB, GlossaryService
from specivo.services.glossary_terms import TERM_MAX
from specivo.services.glossary_views import terms_by_concept
from specivo.web.deps import ProjectForReader, WebUser, redirect_to
from specivo.web.pages.glossary import (
    ConceptId,
    concept_for,
    concept_page_context,
    concept_path,
    list_path,
    nav,
    readable,
    render,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.concept import EntityConcept
    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-glossary"], include_in_schema=False)
_glossary = GlossaryService()

_FIELDS = ("name", "kind", "description")
#: The largest id of an ``Integer`` (int4) primary key; a larger number in a form is no row.
_INT4_MAX = 2_147_483_647


def _row_id(raw: str) -> int | None:
    """*raw* as a row id, or None when it cannot be one (not digits, or out of the int4 range)."""
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 10:
        return None
    number = int(raw)
    return number if 1 <= number <= _INT4_MAX else None


async def _managed(db: AsyncSession, user: User, project: Project, concept_id: int) -> EntityConcept:
    """The concept a write is about, once *user* may read it and manage the glossary (403 otherwise)."""
    concept = await concept_for(db, user, project, concept_id)
    await glossary_access.require_manage(db, user, project)
    return concept


async def _form(request: Request) -> dict[str, str]:
    raw = await request.form()
    return {key: str(value) for key, value in raw.items() if isinstance(value, str)}


async def _attempt[T](db: AsyncSession, write: Callable[[], Awaitable[T]]) -> T | str:
    """Run *write* in a savepoint; a 422 refusal comes back as its sentence, anything else goes on."""
    try:
        async with db.begin_nested():
            return await write()
    except AppError as exc:
        if exc.status_code != 422:
            raise
        return glossary_pages.error_text(exc)


def _field_errors(exc: PydanticValidationError) -> dict[str, str]:
    """The first problem of each field, as a sentence for people."""
    out: dict[str, str] = {}
    for error in exc.errors():
        name = str(error["loc"][0]) if error["loc"] else "name"
        if name == "description":
            out.setdefault(name, _("The description is too long."))
        elif name == "kind":
            out.setdefault(name, _("Pick a kind from the list."))
        else:
            out.setdefault("name", _("Give the concept a name."))
    return out


def _fields(form: dict[str, str]) -> dict[str, Any]:
    return {key: form.get(key, "") for key in _FIELDS}


# ---------------------------------------------------------------------------
# Create and edit (plain forms)
# ---------------------------------------------------------------------------


@router.post("/projects/{project_key}/glossary/new/", response_class=HTMLResponse)
async def glossary_create(request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION):
    """Create a curated concept, then open it to add its aliases."""
    await readable(db, user, project)
    await glossary_access.require_manage(db, user, project)
    form = await _form(request)
    errors: dict[str, str] = {}
    try:
        data = GlossaryConceptCreate(
            name=form.get("name", "").strip(),
            kind=form.get("kind") or "term",
            description=form.get("description") or None,
            match_case=bool(form.get("match_case")),
        )
    except PydanticValidationError as exc:
        errors = _field_errors(exc)
    else:
        made = await _attempt(db, lambda: _glossary.create(db, project, data, user, channel=CHANNEL_WEB))
        if not isinstance(made, str):
            return redirect_to(concept_path(project.key, made.id) + "?notice=created", 303)
        errors = {"name": made}  # a refusal of a create is about its name, its only term
    context = {**nav(user, project), "form": form, "errors": errors}
    return render(request, "pages/glossary/new.html", context, status_code=422)


@router.post("/projects/{project_key}/glossary/{concept_id}/edit/", response_class=HTMLResponse)
async def glossary_edit(
    request: Request, user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
):
    """Change a curated concept's name, kind or description."""
    concept = await _managed(db, user, project, concept_id)
    form = await _form(request)
    errors: dict[str, str] = {}
    try:
        data = GlossaryConceptUpdate(
            name=form.get("name", "").strip(),
            kind=form.get("kind") or "term",
            description=form.get("description") or None,
        )
    except PydanticValidationError as exc:
        errors = _field_errors(exc)
    else:
        done = await _attempt(db, lambda: _glossary.update(db, project, concept, data, user, channel=CHANNEL_WEB))
        if not isinstance(done, str):
            return redirect_to(concept_path(project.key, concept.id) + "?notice=saved", 303)
        errors = {"name": done}
    context = await concept_page_context(db, user, project, concept, errors=errors, form=_fields(form), editing=True)
    return render(request, "pages/glossary/concept.html", context, status_code=422)


@router.post("/projects/{project_key}/glossary/{concept_id}/archive/", response_class=HTMLResponse)
async def glossary_archive(
    user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
) -> Response:
    """Archive a curated concept: it leaves the list and stops matching; Restore brings it back."""
    concept = await _managed(db, user, project, concept_id)
    await _glossary.archive(db, project, concept, user, channel=CHANNEL_WEB)
    return redirect_to(list_path(project.key) + "?notice=archived", 303)


@router.post("/projects/{project_key}/glossary/{concept_id}/restore/", response_class=HTMLResponse)
async def glossary_restore(
    user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
) -> Response:
    """Bring an archived concept back."""
    concept = await _managed(db, user, project, concept_id)
    done = await _attempt(db, lambda: _glossary.restore(db, project, concept, user, channel=CHANNEL_WEB))
    notice = "restore_refused" if isinstance(done, str) else "restored"
    return redirect_to(concept_path(project.key, concept.id) + f"?notice={notice}", 303)


# ---------------------------------------------------------------------------
# Aliases, through htmx
# ---------------------------------------------------------------------------


async def _aliases_block(
    request: Request, db: AsyncSession, user: User, project: Project, concept: EntityConcept, **extra: Any
) -> Response:
    terms = await terms_by_concept(db, [concept.id])
    context = {
        **nav(user, project),
        "concept": {
            "id": concept.id,
            "curated": concept.curated_at is not None,
            "archived": concept.archived_at is not None,
            "terms": terms[concept.id],
        },
        "can": {"manage": True},  # The caller already passed _managed.
        **extra,
    }
    return render(request, "pages/glossary/_aliases.html", context)


@router.post("/projects/{project_key}/glossary/{concept_id}/aliases/add/", response_class=HTMLResponse)
async def glossary_alias_add(
    request: Request, user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
) -> Response:
    """Add one alias; the editor comes back with the alias as a chip, or with what was typed and the refusal."""
    concept = await _managed(db, user, project, concept_id)
    form = await _form(request)
    term = form.get("term", "").strip()[: TERM_MAX + 50]
    match_case = bool(form.get("match_case"))
    if not term:
        return await _aliases_block(request, db, user, project, concept, alias_error=_("Type an alias first."))
    data = GlossaryConceptUpdate(add_aliases=[AliasIn(term=term, match_case=match_case)])
    done = await _attempt(db, lambda: _glossary.update(db, project, concept, data, user, channel=CHANNEL_WEB))
    if isinstance(done, str):
        typed = {"term": term, "match_case": match_case}
        return await _aliases_block(request, db, user, project, concept, alias_error=done, typed=typed)
    return await _aliases_block(request, db, user, project, concept, alias_done=term)


@router.post("/projects/{project_key}/glossary/{concept_id}/aliases/remove/", response_class=HTMLResponse)
async def glossary_alias_remove(
    request: Request, user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
) -> Response:
    """Remove one alias (never the name)."""
    concept = await _managed(db, user, project, concept_id)
    term = (await _form(request)).get("term", "")[: TERM_MAX + 50]
    data = GlossaryConceptUpdate(remove_aliases=[term])
    done = await _attempt(db, lambda: _glossary.update(db, project, concept, data, user, channel=CHANNEL_WEB))
    if isinstance(done, str):
        return await _aliases_block(request, db, user, project, concept, alias_error=done)
    return await _aliases_block(request, db, user, project, concept, alias_removed=term)


# ---------------------------------------------------------------------------
# Reject a mention, through htmx
# ---------------------------------------------------------------------------


async def _reject(db: AsyncSession, user: User, concept: EntityConcept, edge: str) -> str | None:
    """Reject mention *edge* of *concept*; the sentence to show when it is refused, else None."""
    from specivo.core.exceptions import PermissionDeniedError
    from specivo.services.link_review import OP_REJECT, review

    prefix, _sep, number = edge.partition(":")
    mention_id = _row_id(number) if prefix == "mention" else None
    if mention_id is None:
        return _("That mention is no longer there.")
    owner = await db.get(ConceptMention, mention_id)
    if owner is None or owner.concept_id != concept.id:
        return _("That mention is no longer there.")
    try:
        async with db.begin_nested():
            await review(db, user, OP_REJECT, edge)
    except NotFoundError:
        return _("That mention is no longer there.")
    except PermissionDeniedError:
        return _("You do not have permission to reject this mention.")
    except AppError as exc:
        if exc.status_code == 403:
            return _("You do not have permission to reject this mention.")
        return glossary_pages.error_text(exc)
    return None


@router.post("/projects/{project_key}/glossary/{concept_id}/mentions/reject/", response_class=HTMLResponse)
async def glossary_mention_reject(
    request: Request, user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
) -> Response:
    """Reject one mention: it leaves the concept for good (matching and extraction do not bring it back)."""
    concept = await concept_for(db, user, project, concept_id)
    edge = (await _form(request)).get("edge", "")[:40]
    error = await _reject(db, user, concept, edge)
    done = None if error else _("Rejected. This mention will not come back.")
    context = await concept_page_context(db, user, project, concept, mentions_error=error, mentions_done=done)
    return render(request, "pages/glossary/_mentions.html", context)


# ---------------------------------------------------------------------------
# Promote and merge, through htmx
# ---------------------------------------------------------------------------


async def _body(
    request: Request, db: AsyncSession, user: User, project: Project, concept: EntityConcept, **extra: Any
) -> Response:
    context = await concept_page_context(db, user, project, concept, errors={}, form={}, **extra)
    return render(request, "pages/glossary/_concept_body.html", context)


@router.post("/projects/{project_key}/glossary/{concept_id}/promote/", response_class=HTMLResponse)
async def glossary_promote(
    request: Request, user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
) -> Response:
    """Make an extracted concept curated; the concept comes back with the alias editor."""
    concept = await _managed(db, user, project, concept_id)
    done = await _attempt(db, lambda: _glossary.promote(db, project, concept, user, channel=CHANNEL_WEB))
    if isinstance(done, str):
        return await _body(request, db, user, project, concept, body_error=done)
    return await _body(request, db, user, project, done, body_done=_("Promoted. It stays in the glossary."))


@router.get("/projects/{project_key}/glossary/{concept_id}/merge/confirm/", response_class=HTMLResponse)
async def glossary_merge_confirm(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    concept_id: ConceptId,
    into: int | None = Query(None, ge=1, le=2_147_483_647),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The confirmation of a merge into *into*; without *into*, the empty panel (Cancel)."""
    concept = await _managed(db, user, project, concept_id)
    target = None
    error = None
    if into is not None:
        try:
            target = await _glossary.get(db, user, project, into)
        except NotFoundError:
            error = _("That concept is no longer in the glossary.")
        else:
            if target.id == concept.id:
                error, target = _("A concept cannot be merged into itself."), None
            elif target.curated_at is None or target.archived_at is not None:
                error, target = _("Merge into a curated concept that is not archived."), None
    context = {**nav(user, project), "concept": {"id": concept.id, "name": concept.name}, "target": target}
    return render(request, "pages/glossary/_merge_confirm.html", {**context, "merge_error": error})


@router.post("/projects/{project_key}/glossary/{concept_id}/merge/", response_class=HTMLResponse)
async def glossary_merge_into(
    request: Request, user: WebUser, project: ProjectForReader, concept_id: ConceptId, db: AsyncSession = DB_SESSION
) -> Response:
    """Merge this concept into the chosen curated one; the page becomes that concept, at its URL."""
    concept = await _managed(db, user, project, concept_id)
    into_id = _row_id((await _form(request)).get("into", ""))
    if into_id is None:
        return await _body(request, db, user, project, concept, body_error=_("Pick the concept to merge into."))
    name = concept.name
    try:
        into = await _glossary.get(db, user, project, into_id)
    except NotFoundError:
        gone = _("That concept is no longer in the glossary.")
        return await _body(request, db, user, project, concept, body_error=gone)
    done = await _attempt(db, lambda: glossary_merge.merge(db, project, concept, into, user, channel=CHANNEL_WEB))
    if isinstance(done, str):
        return await _body(request, db, user, project, concept, body_error=done)
    message = _("Merged “%(source)s” into “%(target)s”. Its names are now aliases here.") % {
        "source": name,
        "target": done.name,
    }
    response = await _body(request, db, user, project, done, body_done=message, update_title=True)
    response.headers["HX-Push-Url"] = prefixed(concept_path(project.key, done.id))
    return response
