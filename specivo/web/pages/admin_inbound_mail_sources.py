"""Administration → Incoming mail → Sources: the ways mail reaches the instance.

- ``GET  /admin/incoming-mail/sources/``: every source with its health
  (last success, last error, failures in a row), storage share and header
  trust, and the forms to add an HTTP or an IMAP source.
- ``POST /admin/incoming-mail/sources/http/``: create an HTTP source. The
  answer is the list with the source's URL and secret, shown this once and
  never again (no redirect: nothing else holds them).
- ``POST /admin/incoming-mail/sources/imap/``: create an IMAP source.
- ``GET  /admin/incoming-mail/sources/{id}/``: one source: its settings and
  actions.
- ``POST .../{id}/``: name, active, storage share, header trust.
- ``POST .../{id}/imap/``: an IMAP source's mailbox settings and password
  (write-only: never rendered back; empty keeps the stored one).
- ``POST .../{id}/test/``: Test connection (IMAP); the page with the result.
- ``POST .../{id}/rotate/``: a new secret (HTTP), shown this once.
- ``POST .../{id}/purge/``: remove the source's stored raw mail of finished
  messages; the page says how many files went.
- ``POST .../{id}/delete/``: delete it; its messages stay in the log.

The logic is ``MailSourceService`` (the admin API's). Global administrators
only, every change with a signed-in browser session (creating, rotating,
switching on and trust changes need one in the API too).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any

import pydantic
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.inbound_mail import MailSource, MailSourceKind
from specivo.models.user import User
from specivo.services.inbound_mail import health
from specivo.services.inbound_mail.sources.admin import KEEP, MailSourceService
from specivo.services.inbound_mail.sources.delivery import source_share_bytes, source_stored_bytes
from specivo.services.inbound_mail.sources.http import inbound_url
from specivo.services.inbound_mail.sources.imap_client import ImapConfig
from specivo.web.deps import redirect_to
from specivo.web.inbound_mail_labels import mail_size
from specivo.web.pages.admin import require_admin, require_admin_session
from specivo.web.pages.admin_inbound_mail import SECTION, render

router = APIRouter(tags=["web-admin"], include_in_schema=False)

SOURCES = SECTION + "sources/"
_service = MailSourceService()
_LIST_NOTICES = frozenset({"created", "deleted"})
_SOURCE_NOTICES = frozenset({"saved", "purged"})
_TLS_MODES = ("tls", "starttls", "none")
_AFTER_FETCH = ("seen", "move", "delete")


def _imap_messages() -> dict[str, str]:
    """A message per mailbox field, for what ``ImapConfig`` refuses."""
    return {
        "host": _("Enter a host name or IP address, without a scheme, port or path"),
        "port": _("Enter a port from 1 to 65535, or leave it empty for the usual one"),
        "tls": _("Choose one of the options"),
        "username": _("Enter the mailbox user name"),
        "folder": _("Enter a folder name"),
        "after_fetch": _("Choose one of the options"),
        "move_to": _("Enter another folder than the one polled, for fetched mail to move to"),
    }


def health_of(source: MailSource) -> str:
    """``off``, ``failing``, ``warning`` (failed lately), ``ok`` or ``waiting`` (nothing yet)."""
    if not source.is_active:
        return "off"
    if source.consecutive_failures >= health.SOURCE_FAILURES:
        return "failing"
    if source.consecutive_failures:
        return "warning"
    return "ok" if source.last_success_at else "waiting"


@dataclass(slots=True)
class ImapForm:
    """The IMAP fields as shown: the stored settings, or the fields as posted. Never the password."""

    name: str = ""
    host: str = ""
    port: str = ""
    tls: str = "tls"
    username: str = ""
    folder: str = "INBOX"
    after_fetch: str = "seen"
    move_to: str = ""
    errors: dict[str, str] = field(default_factory=dict)


def _imap_form_of(source: MailSource) -> ImapForm:
    config = source.config or {}
    return ImapForm(
        name=source.name,
        host=str(config.get("host") or ""),
        port=str(config.get("port") or ""),
        tls=str(config.get("tls") or "tls"),
        username=str(config.get("username") or ""),
        folder=str(config.get("folder") or "INBOX"),
        after_fetch=str(config.get("after_fetch") or "seen"),
        move_to=str(config.get("move_to") or ""),
    )


def _posted_imap(data: Any) -> ImapForm:
    def text(name: str, limit: int = 400) -> str:
        return str(data.get(name) or "")[:limit]

    return ImapForm(
        name=text("name", 200),
        host=text("host", 300),
        port=text("port", 10),
        tls=text("tls", 20),
        username=text("username", 400),
        folder=text("folder", 300),
        after_fetch=text("after_fetch", 20),
        move_to=text("move_to", 300),
    )


def _config_of(form: ImapForm) -> ImapConfig | None:
    """The mailbox settings of *form*, or None with a message per refused field in ``form.errors``."""
    port = form.port.strip()
    raw: dict[str, Any] = {
        "host": form.host,
        "port": int(port) if port.isdigit() else (port or None),
        "tls": form.tls,
        "username": form.username,
        "folder": form.folder or "INBOX",
        "after_fetch": form.after_fetch,
        "move_to": form.move_to.strip() or None,
    }
    try:
        return ImapConfig.model_validate(raw)
    except pydantic.ValidationError as exc:
        messages = _imap_messages()
        for error in exc.errors():
            name = str(error["loc"][0]) if error["loc"] else "move_to"
            form.errors.setdefault(name, messages.get(name, _("Check this value")))
        return None


@dataclass(slots=True)
class _Shown:
    """What a page shows once: a minted secret, a connection check, a refusal."""

    minted: dict[str, str] | None = None
    secret: str | None = None
    check: dict[str, Any] | None = None
    problem: str = ""
    general_errors: dict[str, str] = field(default_factory=dict)
    #: The source form as posted, shown again after a refused save.
    posted: dict[str, Any] | None = None


async def _apply(db: AsyncSession, run: Callable[[], Awaitable[Any]]) -> tuple[Any, AppError | None]:
    """Run a change in a savepoint; its result and the refusal, if any (the savepoint alone is rolled back)."""
    try:
        async with db.begin_nested():
            return await run(), None
    except AppError as exc:
        return None, exc


def _source_view(source: MailSource) -> dict[str, Any]:
    return {"source": source, "health": health_of(source), "is_imap": source.kind == MailSourceKind.IMAP.value}


def _quota_context() -> dict[str, Any]:
    settings = get_settings()
    return {"quota_mb": settings.mail_in_storage_quota_mb, "raw_retention_days": settings.mail_in_raw_retention_days}


async def _list_page(
    request: Request,
    db: AsyncSession,
    user: User,
    *,
    imap_form: ImapForm | None = None,
    shown: _Shown | None = None,
    notice: str = "",
    status_code: int = 200,
) -> Response:
    sources = await _service.list_all(db)
    context = {
        "sources": [_source_view(source) for source in sources],
        "imap_form": imap_form or ImapForm(),
        "shown": shown or _Shown(),
        "notice": notice if notice in _LIST_NOTICES else "",
        "tls_modes": _TLS_MODES,
        "after_fetch_modes": _AFTER_FETCH,
        **_quota_context(),
    }
    return render(request, "pages/admin/inbound_mail_sources.html", user, "sources", context, status_code)


async def _source_page(
    request: Request,
    db: AsyncSession,
    user: User,
    source: MailSource,
    *,
    imap_form: ImapForm | None = None,
    shown: _Shown | None = None,
    notice: str = "",
    purged: int | None = None,
    status_code: int = 200,
) -> Response:
    context = {
        **_source_view(source),
        "imap_form": imap_form or _imap_form_of(source),
        "shown": shown or _Shown(),
        "notice": notice if notice in _SOURCE_NOTICES else "",
        "purged": purged,
        "tls_modes": _TLS_MODES,
        "after_fetch_modes": _AFTER_FETCH,
        "crumb": source.name,
        "stored_bytes": await source_stored_bytes(db, source.id),
        "share_bytes": await source_share_bytes(db, source),
        "mail_size": mail_size,
        **_quota_context(),
    }
    return render(request, "pages/admin/inbound_mail_source.html", user, "sources", context, status_code)


@router.get(SOURCES, response_class=HTMLResponse)
async def sources_page(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    notice: str = Query("", max_length=20),
) -> Response:
    """Every source with its health, and the forms to add one."""
    return await _list_page(request, db, user, notice=notice)


@router.post(SOURCES + "http/", response_model=None)
async def create_http_source(
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Create an HTTP source; the list with its URL and secret, shown this once."""
    name = str((await request.form()).get("name") or "")[:200]
    minted, exc = await _apply(db, lambda: _service.create_http(db, name=name, actor=user, request=request))
    if exc is not None:
        return await _list_page(request, db, user, shown=_Shown(problem=exc.message), status_code=422)
    await db.commit()
    shown = _Shown(minted={"name": minted.source.name, "url": inbound_url(minted.token), "secret": minted.secret})
    return await _list_page(request, db, user, shown=shown, status_code=201)


@router.post(SOURCES + "imap/", response_model=None)
async def create_imap_source(
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Create an IMAP source; the form again with the refused fields (never the password)."""
    data = await request.form()
    form = _posted_imap(data)
    password = str(data.get("password") or "")
    config = _config_of(form)
    if not password:
        form.errors["password"] = _("Password must not be empty")
    if config is None or form.errors:
        return await _list_page(request, db, user, imap_form=form, status_code=422)
    _created, exc = await _apply(
        db,
        lambda: _service.create_imap(db, name=form.name, config=config, password=password, actor=user, request=request),
    )
    if exc is not None:
        form.errors[exc.field or "name"] = exc.message
        return await _list_page(request, db, user, imap_form=form, status_code=422)
    await db.commit()
    return redirect_to(SOURCES + "?notice=created", 303)


@router.get(SOURCES + "{source_id}/", response_class=HTMLResponse)
async def source_page(
    source_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    notice: str = Query("", max_length=20),
    purged: int | None = Query(None, ge=0, le=10_000_000),
) -> Response:
    """One source: its settings, health and actions."""
    source = await _service.get(db, source_id)
    return await _source_page(request, db, user, source, notice=notice, purged=purged)


def _share_of(text: str) -> int | None | str:
    """The posted storage share: None (equal share), a whole number, or the text as typed (refused)."""
    stripped = text.strip()
    if not stripped:
        return None
    return int(stripped) if stripped.isdigit() and len(stripped) <= 9 else stripped


@router.post(SOURCES + "{source_id}/", response_model=None)
async def update_source(
    source_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Rename, switch on or off, set the storage share or the header trust."""
    source = await _service.get(db, source_id)
    data = await request.form()
    name = str(data.get("name") or "")[:200]
    is_active = data.get("is_active") == "1"
    share_text = str(data.get("storage_share_mb") or "")[:20]
    trust = data.get("trust_auth_results") == "1"
    posted = {"name": name, "is_active": is_active, "storage_share_mb": share_text, "trust_auth_results": trust}
    share = _share_of(share_text)

    async def run() -> None:
        await _service.update(
            db,
            source,
            actor=user,
            name=name,
            is_active=is_active,
            storage_share_mb=share if "storage_share_mb" in data else KEEP,
            trust_auth_results=trust,
            request=request,
        )

    _done, exc = await _apply(db, run)
    if exc is not None:
        await db.refresh(source)
        shown = _Shown(general_errors={exc.field or "name": exc.message}, posted=posted)
        return await _source_page(request, db, user, source, shown=shown, status_code=422)
    await db.commit()
    return redirect_to(f"{SOURCES}{source_id}/?notice=saved", 303)


@router.post(SOURCES + "{source_id}/imap/", response_model=None)
async def update_imap_source(
    source_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """New mailbox settings and/or password; an empty password keeps the stored one."""
    source = await _service.get(db, source_id)
    data = await request.form()
    form = _posted_imap(data)
    form.name = source.name
    password = str(data.get("password") or "") or None
    config = _config_of(form)
    if config is None:
        return await _source_page(request, db, user, source, imap_form=form, status_code=422)
    _done, exc = await _apply(
        db, lambda: _service.update_imap(db, source, actor=user, config=config, password=password, request=request)
    )
    if exc is not None:
        await db.refresh(source)
        form.errors[exc.field or "host"] = exc.message
        return await _source_page(request, db, user, source, imap_form=form, status_code=422)
    await db.commit()
    return redirect_to(f"{SOURCES}{source_id}/?notice=saved", 303)


@router.post(SOURCES + "{source_id}/test/", response_model=None)
async def test_source(
    source_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Log in to the mailbox and select its folder, fetching nothing; the page with the result."""
    source = await _service.get(db, source_id)
    try:
        check = await _service.check_connection(db, source)
    except AppError as exc:
        return await _source_page(request, db, user, source, shown=_Shown(problem=exc.message), status_code=422)
    result = {"ok": check.ok, "error": check.error, "reason": check.reason, "messages": check.messages}
    return await _source_page(request, db, user, await _service.get(db, source_id), shown=_Shown(check=result))


@router.post(SOURCES + "{source_id}/rotate/", response_model=None)
async def rotate_source_secret(
    source_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """A new secret for an HTTP source, shown this once; the old one stops at once."""
    source = await _service.get(db, source_id)
    secret, exc = await _apply(db, lambda: _service.rotate_secret(db, source, actor=user, request=request))
    if exc is not None:
        return await _source_page(request, db, user, source, shown=_Shown(problem=exc.message), status_code=422)
    await db.commit()
    return await _source_page(request, db, user, source, shown=_Shown(secret=secret))


@router.post(SOURCES + "{source_id}/purge/", response_model=None)
async def purge_source_raw(
    source_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Remove the source's stored raw mail of finished messages; the page says how many files went."""
    source = await _service.get(db, source_id)
    files = await _service.purge_raw(db, source, actor=user, request=request)
    await db.commit()
    return redirect_to(f"{SOURCES}{source_id}/?notice=purged&purged={files}", 303)


@router.post(SOURCES + "{source_id}/delete/", response_model=None)
async def delete_source(
    source_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete the source; its messages stay in the log, without a source."""
    source = await _service.get(db, source_id)
    await _service.delete(db, source, actor=user, request=request)
    await db.commit()
    return redirect_to(SOURCES + "?notice=deleted", 303)
