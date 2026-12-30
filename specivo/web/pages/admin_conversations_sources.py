"""Administration → Conversations → Sources: the bots that send chats, and their keys.

- ``GET  /admin/conversations/sources/``: every source with its account,
  status, chats and last ingest, and what a bot service needs.
- ``GET  .../sources/new/`` and ``POST .../sources/``: a new source, with a
  new service account (role "Conversation bot" in the picked projects) or an
  existing one. With a new account the answer is the source's page with the
  account's API key, shown this once and never again (no redirect: nothing
  else holds it).
- ``GET, POST .../sources/{id}/``: one source and its settings.
- ``POST .../{id}/status/``: pause or resume it.
- ``POST .../{id}/key/``: another API key for its account, shown this once,
  and the role in more projects.
- ``GET .../sources/projects/`` and ``.../accounts/``: what the search fields
  suggest.

The logic is ``conversation_bots`` and the conversations ``SourceService``.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any

import pydantic
from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse, Response

from specivo.conversations import api as conversations
from specivo.conversations.schemas.source import SourceCreate, SourceOut, SourceUpdate
from specivo.core.app_url import absolute_url
from specivo.core.exceptions import AppError, ConflictError
from specivo.core.i18n import gettext as _
from specivo.services import conversation_bots
from specivo.services.conversation_bots import BotSourceCreate, NewKey
from specivo.web import form_once
from specivo.web.deps import redirect_to
from specivo.web.meeting_form import posted_id
from specivo.web.page_answers import MAX_SUGGESTIONS, PageRequest, field_errors, suggestions, text_of, texts_of
from specivo.web.pages.admin_conversations import SECTION, AdminPage, render
from specivo.web.pagination import LIST_PAGING, Paging

if TYPE_CHECKING:
    from starlette.datastructures import FormData

    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-admin"], include_in_schema=False)

SOURCES = SECTION + "sources/"
_service = conversations.SourceService()
_NOTICES = frozenset({"created", "saved", "paused", "resumed"})


@dataclass(slots=True)
class SourceForm:
    """A source as typed: a new one, or the settings of one there is."""

    kind: str = "telegram"
    name: str = ""
    account: str = "new"
    login: str = ""
    service_account_id: str = ""
    projects: list[str] = field(default_factory=list)
    require_notice: bool = True
    on_source_delete: str = "purge"
    default_access: str = "members"
    lock_version: str = ""
    form_token: str = ""
    errors: dict[str, str] = field(default_factory=dict)

    def settings(self) -> dict[str, Any]:
        return {
            "require_notice": self.require_notice,
            "on_source_delete": self.on_source_delete,
            "default_access": self.default_access,
        }

    def refuse(self, exc: AppError) -> None:
        """The service's refusal at the field it names, else on the whole form."""
        name = exc.field or "form"
        if isinstance(exc, ConflictError) and not self.lock_version:  # of a new source: the login is taken
            name = "login"
        self.errors[name if name in _messages() else "form"] = exc.message


def _messages() -> dict[str, str]:
    return {
        "kind": _("Choose one of the options"),
        "name": _("Give the source a name of at most 100 characters, on one line"),
        "login": _("Use 3 to 100 lower-case letters, digits, hyphens and underscores"),
        "service_account_id": _("Choose an active service account that is not an administrator"),
        "projects": _("Choose 1 to %(count)s projects the bot sends to") % {"count": conversation_bots.MAX_PROJECTS},
        "on_source_delete": _("Choose one of the options"),
        "default_access": _("Choose one of the options"),
    }


def _posted(data: FormData) -> SourceForm:
    return SourceForm(
        kind=text_of(data, "kind", 20),
        name=text_of(data, "name", 200),
        account="existing" if data.get("account") == "existing" else "new",
        login=text_of(data, "login", 200).strip(),
        service_account_id=text_of(data, "service_account_id", 20),
        projects=texts_of(data, "projects"),
        require_notice=data.get("require_notice") == "1",
        on_source_delete=text_of(data, "on_source_delete", 20),
        default_access=text_of(data, "default_access", 20),
        lock_version=text_of(data, "lock_version", 20),
        form_token=text_of(data, form_once.FIELD, 100),
    )


def _form_of(source: SourceOut) -> SourceForm:
    return SourceForm(
        kind=source.kind,
        name=source.name,
        account="existing",
        service_account_id=str(source.service_account_id or ""),
        lock_version=str(source.lock_version),
        **source.settings.model_dump(),
    )


def _parsed[M: pydantic.BaseModel](model: type[M], form: SourceForm, values: dict[str, Any]) -> M | None:
    """*values* as the service takes them, or None with a message per refused field in ``form.errors``."""
    try:
        return model.model_validate(values)
    except pydantic.ValidationError as exc:
        form.errors.update(field_errors(exc, _messages(), _("Check this form")))
        return None


# ---------------------------------------------------------------------------
# What the search fields suggest
# ---------------------------------------------------------------------------


def _project_rows(projects: list[Project]) -> list[tuple[str, str, str]]:
    return [(project.key, project.name, project.key) for project in projects]


def _account_row(account: User) -> tuple[str, str, str]:
    return str(account.id), account.display_name or account.login, account.login


@router.get(SOURCES + "projects/", response_model=None)
async def suggest_projects(
    page: AdminPage,
    q: Annotated[str, Query(max_length=100)] = "",
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_SUGGESTIONS)] = 20,
) -> Response:
    """Projects with the Conversations module on."""
    return suggestions(_project_rows(await conversation_bots.projects_to_pick(page.db, q, offset, limit)))


@router.get(SOURCES + "accounts/", response_model=None)
async def suggest_accounts(
    page: AdminPage,
    q: Annotated[str, Query(max_length=100)] = "",
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_SUGGESTIONS)] = 20,
) -> Response:
    """Active service accounts that are no administrators."""
    return suggestions(map(_account_row, await conversation_bots.accounts_to_pick(page.db, q, offset, limit)))


# ---------------------------------------------------------------------------
# The list and a new source
# ---------------------------------------------------------------------------


@router.get(SOURCES, response_class=HTMLResponse)
async def sources_page(page: AdminPage, paging: Annotated[Paging, Depends(LIST_PAGING)]) -> Response:
    """Every source with what it feeds."""
    rows, total = await _service.list_all(page.db, paging.offset, paging.limit)
    facts = await conversations.source_facts.facts(page.db, [row.id for row in rows])
    accounts = await conversation_bots.accounts_by_ids(page.db, [row.service_account_id for row in rows])
    listed = [(row, facts[row.id], accounts.get(row.service_account_id or 0)) for row in rows]
    context = {"sources": listed, "total": total, "paging": paging, "app_address": absolute_url("/")}
    return await render(page, "conversations_sources.html", "sources", context)


async def _new_page(page: PageRequest, form: SourceForm, status_code: int = 200) -> Response:
    chosen = await conversation_bots.active_account(page.db, posted_id(form.service_account_id))
    context = {
        "form": form,
        "chosen_account": _choice(_account_row(chosen)) if chosen is not None else None,
        "chosen_projects": await _picked_projects(page, form.projects),
        "form_token": form_once.new_token(),
        "crumb": _("New source"),
    }
    return await render(page, "conversations_source_new.html", "sources", context, status_code)


def _choice(row: tuple[str, str, str]) -> dict[str, str]:
    return dict(zip(("id", "name", "note"), row, strict=True))


async def _picked_projects(page: PageRequest, keys: list[str]) -> list[dict[str, str]]:
    names = await conversation_bots.project_names(page.db, keys)
    return [_choice((key, names.get(key, key), key)) for key in keys]


@router.get(SOURCES + "new/", response_class=HTMLResponse)
async def new_source_page(page: AdminPage) -> Response:
    return await _new_page(page, SourceForm())


@router.post(SOURCES, response_model=None)
async def create_source(page: AdminPage) -> Response:
    """Create the source; with a new account, its page with the API key, shown this once."""
    form = _posted(await page.request.form())
    if form.account == "existing":
        return await _create_for_account(page, form)
    values = {"kind": form.kind, "name": form.name, "login": form.login, "projects": form.projects}
    data = _parsed(BotSourceCreate, form, {**values, "settings": form.settings()})
    if data is None:
        return await _new_page(page, form, 422)

    async def create() -> NewKey:
        async with _first_time(page, form):
            return await conversation_bots.create_with_account(page.db, data, page.user, page.request)

    minted = await page.attempt(create, form.refuse)
    if minted is None:
        return await _new_page(page, form, 422)
    return await _source_page(page, minted.source_id, Shown(minted=minted, notice="created"), 201)


def _first_time(page: PageRequest, form: SourceForm) -> AbstractAsyncContextManager[None]:
    message = _("This form was sent already. Look for the source in the list before you send it again.")
    return form_once.once(page.user.id, form.form_token, message)


async def _create_for_account(page: PageRequest, form: SourceForm) -> Response:
    account_id = posted_id(form.service_account_id)
    values = {"kind": form.kind, "name": form.name, "service_account_id": account_id, "settings": form.settings()}
    data = _parsed(SourceCreate, form, values)
    if data is None:
        return await _new_page(page, form, 422)

    async def create() -> conversations.ChatSource:
        async with _first_time(page, form):
            return await conversation_bots.create_for_account(page.db, data, page.user)

    source = await page.attempt(create, form.refuse)
    if source is None:
        return await _new_page(page, form, 422)
    return redirect_to(f"{SOURCES}{source.id}/?notice=created", 303)


# ---------------------------------------------------------------------------
# One source
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class KeyForm:
    """The form for another key: the projects to add, and what was wrong."""

    projects: list[str] = field(default_factory=list)
    error: str = ""


@dataclass(slots=True)
class Shown:
    """What the page of a source shows besides the source: a refused form, a key this once, a sentence."""

    form: SourceForm | None = None
    key_form: KeyForm = field(default_factory=KeyForm)
    minted: NewKey | None = None
    notice: str = ""
    problem: str = ""


async def _source_page(page: PageRequest, source_id: int, shown: Shown, status_code: int = 200) -> Response:
    row = await _service.get(page.db, source_id)
    source = (await _service.to_out(page.db, [row], page.user))[0]
    form = shown.form or _form_of(source)
    chosen = await conversation_bots.active_account(page.db, posted_id(form.service_account_id))
    context = {
        "source": source,
        "facts": (await conversations.source_facts.facts(page.db, [source.id]))[source.id],
        "form": form,
        "key_form": shown.key_form,
        "bot": await conversation_bots.account_of(page.db, source.service_account_id),
        "form_token": form_once.new_token(),
        "chosen_account": _choice(_account_row(chosen)) if chosen is not None else None,
        "chosen_projects": await _picked_projects(page, shown.key_form.projects),
        "minted": shown.minted,
        "notice": shown.notice if shown.notice in _NOTICES else "",
        "problem": shown.problem,
        "app_address": absolute_url("/"),
        "crumb": source.name,
    }
    return await render(page, "conversations_source.html", "sources", context, status_code)


@router.get(SOURCES + "{source_id}/", response_class=HTMLResponse)
async def source_page(source_id: int, page: AdminPage, notice: Annotated[str, Query(max_length=20)] = "") -> Response:
    return await _source_page(page, source_id, Shown(notice=notice))


@router.post(SOURCES + "{source_id}/", response_model=None)
async def update_source(source_id: int, page: AdminPage) -> Response:
    """Save the name, the account and the settings."""
    await _service.get(page.db, source_id)
    form = _posted(await page.request.form())
    values = {"lock_version": posted_id(form.lock_version), "name": form.name, "settings": form.settings()}
    if form.service_account_id:  # none, as when the account can no longer be picked: it stays
        values["service_account_id"] = posted_id(form.service_account_id)
    data = _parsed(SourceUpdate, form, values)
    if data is not None:
        saved = await page.attempt(lambda: _service.update(page.db, source_id, data, page.user), form.refuse)
        if saved is not None:
            return redirect_to(f"{SOURCES}{source_id}/?notice=saved", 303)
    return await _source_page(page, source_id, Shown(form=form), 422)


@router.post(SOURCES + "{source_id}/status/", response_model=None)
async def change_source_status(source_id: int, page: AdminPage) -> Response:
    """Pause the source, or take its messages again."""
    data = await page.request.form()
    status = "paused" if data.get("status") == "paused" else "active"
    change = SourceUpdate(lock_version=posted_id(text_of(data, "lock_version", 20)) or 0, status=status)
    problems: list[AppError] = []
    saved = await page.attempt(lambda: _service.update(page.db, source_id, change, page.user), problems.append)
    if saved is not None:
        return redirect_to(f"{SOURCES}{source_id}/?notice={'paused' if status == 'paused' else 'resumed'}", 303)
    return await _source_page(page, source_id, Shown(problem=problems[0].message), problems[0].status_code)


@router.post(SOURCES + "{source_id}/key/", response_model=None)
async def make_source_key(source_id: int, page: AdminPage) -> Response:
    """Another API key for the source's account, shown this once."""
    await _service.get(page.db, source_id)
    data = await page.request.form()
    projects = texts_of(data, "projects")
    key_form = KeyForm(projects)

    def refuse(exc: AppError) -> None:
        key_form.error = exc.message

    async def mint() -> NewKey:
        message = _("This form was sent already and made a key. If you did not see it, revoke it and make another.")
        async with form_once.once(page.user.id, text_of(data, form_once.FIELD, 100), message):
            return await conversation_bots.mint_key(page.db, source_id, projects, page.user, page.request)

    minted = await page.attempt(mint, refuse)
    if minted is None:
        return await _source_page(page, source_id, Shown(key_form=key_form), 422)
    return await _source_page(page, source_id, Shown(minted=minted), 201)
