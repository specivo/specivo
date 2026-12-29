"""Web layer dependencies: template loading and optional auth."""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import AsyncGenerator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, NamedTuple, overload
from urllib.parse import quote

from fastapi import Depends, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, FileSystemLoader, pass_context
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import base_path, prefixed, redirect_destination, strip_base
from specivo.core.app_url import safe_next_path as safe_next_path
from specivo.core.colour_contrast import readable_text_on
from specivo.core.database import DB_SESSION
from specivo.core.email_address import readable_email
from specivo.core.middleware import (
    ANONYMOUS_READER_STATE_KEY,
    ROBOTS_INDEX,
    ROBOTS_NOINDEX_FOLLOW,
    ROBOTS_STATE_KEY,
)
from specivo.core.time_span import span_end
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "themes"
SHARED_DIR = Path(__file__).resolve().parent.parent / "templates" / "_shared"

logger = logging.getLogger(__name__)

# Plugin asset URLs populated by setup_plugin_assets() at startup.
_plugin_css_files: list[str] = []
_plugin_js_files: list[str] = []


def _resolve_git_commit() -> str:
    """Resolve the short git commit hash once at import time.

    Tries ``/app`` first (Docker), then the package source directory (local dev),
    and finally falls back to the ``GIT_COMMIT`` environment variable.
    """
    # The source tree lives two levels above this file (specivo/web/deps.py).
    _src_dir = str(Path(__file__).resolve().parent.parent.parent)
    for cwd in ("/app", _src_dir):
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=2,
                cwd=cwd,
            )
            commit = result.stdout.strip()
            if commit:
                return commit
        except OSError, subprocess.SubprocessError:
            continue
    return os.environ.get("GIT_COMMIT", "")


_git_commit: str = _resolve_git_commit()

# Versioned (content-hashed) bundle filenames populated by
# setup_versioned_assets() at startup from the esbuild manifests. Defaults are
# the un-hashed names so templates still render if a build manifest is missing.
_versioned_assets: dict[str, str] = {
    "specivo.min.css": "specivo.min.css",
    "alpine-init.min.js": "alpine-init.min.js",
    "app.min.js": "app.min.js",
    "spend-chart.min.js": "spend-chart.min.js",
    "link-graph.min.js": "link-graph.min.js",
    "timeline.min.js": "timeline.min.js",
}

# Brand name — populated from DB setting at startup, updated via admin.
_brand_name: str = "Specivo"


def set_brand_name(name: str) -> None:
    """Update the in-memory brand name (called from startup/admin)."""
    global _brand_name
    _brand_name = name or "Specivo"


def get_brand_name() -> str:
    return _brand_name


async def get_active_sprint_id(db, project_id: int) -> int | None:
    """Return the active sprint ID for a project, or None."""
    from sqlalchemy import select

    from specivo.models.sprint import Sprint

    result = await db.execute(select(Sprint.id).where(Sprint.project_id == project_id, Sprint.status == "active"))
    row = result.first()
    return row[0] if row else None


@overload
def _to_user_tz(dt: datetime, tz_name: str = ...) -> datetime: ...
@overload
def _to_user_tz(dt: None, tz_name: str = ...) -> None: ...
def _to_user_tz(dt: datetime | None, tz_name: str = "UTC") -> datetime | None:
    """Convert a UTC datetime to the given IANA timezone.

    Returns a timezone-aware datetime in the user's local timezone.
    If *tz_name* is invalid, falls back to UTC silently.
    """
    if dt is None:
        return None
    from datetime import UTC
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    try:
        tz = ZoneInfo(tz_name) if tz_name else UTC
    except ZoneInfoNotFoundError, KeyError:
        tz = UTC

    return dt.astimezone(tz)


def _localtime(dt: datetime | None, tz_name: str = "UTC", seconds: bool = False) -> str:
    """Jinja2 filter: convert UTC datetime to user timezone, format as 'YYYY-MM-DD HH:MM'.

    With ``seconds=true`` the format is 'YYYY-MM-DD HH:MM:SS' (the audit log,
    where several events often share a minute).

    Usage in templates: ``{{ dt | localtime(user.timezone) }}``,
    ``{{ dt | localtime(user.timezone, seconds=true) }}``
    """
    local_dt = _to_user_tz(dt, tz_name)
    if local_dt is None:
        return ""
    return local_dt.strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def _localdt(dt, tz_name: str = "UTC", style: str = "datetime") -> str:
    """Jinja2 filter: convert UTC datetime to user timezone, formatted for the active locale.

    *style* is ``"datetime"`` (medium date plus 24-hour time) or a CLDR date
    skeleton such as ``"yMMMd"``. Month names and field order follow the
    viewer's language, so no strftime pattern (which is always English) is used.

    Usage in templates: ``{{ dt | localdt(user.timezone) }}``,
    ``{{ dt | localdt(user.timezone, 'yMMMd') }}``
    """
    from specivo.core.i18n import format_date, format_datetime

    local_dt = _to_user_tz(dt, tz_name)
    if local_dt is None:
        return ""
    if style == "datetime":
        return format_datetime(local_dt)
    return format_date(local_dt, style)


def _localdate(value, skeleton: str = "yMMMd") -> str:
    """Jinja2 filter: format a calendar date for the active locale.

    For ``date`` values that carry no timezone (due dates, sprint ranges).
    Usage in templates: ``{{ sprint.start_date | localdate('MMMd') }}``
    """
    from specivo.core.i18n import format_date

    if value is None:
        return ""
    return format_date(value, skeleton)


def _timeago(  # noqa: C901
    dt,
    tz_name: str = "UTC",
    mode: str = "smart",
    now: datetime | None = None,
) -> str:
    """Convert a datetime to a human-readable relative time string.

    The *tz_name* parameter is used when the mode falls back to an absolute
    date — relative times ("5 min ago") are timezone-agnostic, but the
    "yesterday" boundary and formatted dates use the user's timezone.

    Modes:
      "smart" (default): elapsed time wins for recent items, calendar labels
        apply to older ones:
          - under 24 hours old → relative ("just now", "5 min ago", "3 hrs ago"),
            even when the item falls on the previous calendar day (a comment
            posted at 23:58 still reads "7 min ago" at 00:05);
          - 24 hours or older and on the previous calendar day in the user's
            timezone → "Yesterday";
          - anything older → date ("Mar 28", or "Mar 28, 2025" for other years).
      "relative": always relative ("5 min ago", "3 days ago", "2 months ago")
      "date": always show date ("Mar 28" or "Mar 28, 2025")

    Labels and dates are rendered in the active locale. *now* defaults to the
    current time; pass an aware datetime to render against a fixed reference
    point (naive values are treated as UTC).
    """
    if dt is None:
        return ""
    from datetime import UTC, timedelta

    from specivo.core.i18n import format_date, ngettext
    from specivo.core.i18n import gettext as _

    if now is None:
        now = datetime.now(UTC)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    delta = now - dt
    seconds = int(delta.total_seconds())

    # Convert to user timezone for date boundary comparisons
    local_dt = _to_user_tz(dt, tz_name)
    local_now = _to_user_tz(now, tz_name)
    today = local_now.date()
    dt_date = local_dt.date()

    def _date() -> str:
        return format_date(local_dt, "MMMd" if dt_date.year == today.year else "yMMMd")

    if mode == "date":
        return _date()

    # Relative time calculation (shared by "smart" and "relative")
    def _relative() -> str:
        if seconds < 60:
            return _("just now")
        minutes = seconds // 60
        if minutes < 60:
            return _("%(count)s min ago") % {"count": minutes}
        hours = minutes // 60
        if hours < 24:
            return ngettext("%(num)d hr ago", "%(num)d hrs ago", hours) % {"num": hours}
        days = seconds // 86400
        if days < 7:
            return ngettext("%(num)d day ago", "%(num)d days ago", days) % {"num": days}
        if days < 30:
            weeks = days // 7
            return ngettext("%(num)d week ago", "%(num)d weeks ago", weeks) % {"num": weeks}
        months = days // 30
        if months < 12:
            return ngettext("%(num)d month ago", "%(num)d months ago", months) % {"num": months}
        years = months // 12
        return ngettext("%(num)d year ago", "%(num)d years ago", years) % {"num": years}

    if mode == "relative":
        return _relative()

    # "smart" mode: recent → relative, previous day → "Yesterday", older → date.
    # Elapsed time is checked before the calendar date so the midnight boundary
    # never turns something minutes old into "Yesterday".
    if seconds < 86400:
        return _relative()

    if dt_date == today - timedelta(days=1):
        return _("Yesterday")

    return _date()


class _BasePath:
    """The ``base`` template global: renders as :func:`base_path`, read on every render.

    Read lazily rather than stored as a string, so a settings override (tests
    re-create the app with another ``STEALTH_PREFIX``) is seen by templates
    built before it. The prefix is restricted to unreserved URL characters
    (``normalize_prefix``), so it needs no escaping in an attribute or a JS
    string literal.
    """

    __slots__ = ()

    def __str__(self) -> str:
        return base_path()

    def __html__(self) -> str:
        return base_path()

    def __bool__(self) -> bool:
        return bool(base_path())

    def __add__(self, other: str) -> str:
        return base_path() + other

    def __radd__(self, other: str) -> str:
        return other + base_path()

    def __eq__(self, other: object) -> bool:
        return str(self) == other

    def __hash__(self) -> int:
        return hash(str(self))

    def __repr__(self) -> str:
        return f"BasePath({base_path()!r})"


BASE_PATH = _BasePath()


def _prefixed_filter(value: object) -> object:
    """Template filter: an application path (``/data/avatars/...``) with the URL prefix.

    Like :func:`prefixed`, a path already under the prefix is left as it is.
    Anything that is not a root-relative path (an absolute URL, ``""``,
    ``None``) is returned as it is, so stored values that may hold either
    can go through it.
    """
    if isinstance(value, str) and value.startswith("/") and not value.startswith(("//", "/\\")):
        return prefixed(value)
    return value


def get_templates(theme: str = "default") -> Jinja2Templates:  # noqa: C901, PLR0915
    """Build a Jinja2Templates instance with theme-aware ChoiceLoader.

    Resolution order:
    1. Custom theme from data dir (``data/themes/{theme}/``, user-provided)
    2. Built-in theme (``specivo/templates/themes/{theme}/``, if not "default")
    3. Default theme (``specivo/templates/themes/default/``, always present)
    4. Custom error pages (``data/errors/``, user-provided: 403.html, 404.html, 500.html)
    5. Shared templates (``specivo/templates/_shared/``) for error pages

    Missing directories are silently skipped — the app never breaks if a
    custom folder doesn't exist.
    """
    from specivo.core.config import get_settings

    settings = get_settings()
    loaders: list[FileSystemLoader] = []

    if theme != "default":
        # Custom theme from data mount (user-provided overrides)
        custom_theme_dir = Path(settings.custom_themes_dir) / theme
        if custom_theme_dir.is_dir():
            loaders.append(FileSystemLoader(str(custom_theme_dir)))

        # Built-in theme (baked into image)
        builtin_dir = TEMPLATES_DIR / theme
        if builtin_dir.is_dir():
            loaders.append(FileSystemLoader(str(builtin_dir)))

    # Default theme (always present)
    loaders.append(FileSystemLoader(str(TEMPLATES_DIR / "default")))

    # Custom error pages from data mount (403.html, 404.html, 500.html)
    custom_errors_dir = Path(settings.custom_errors_dir)
    if custom_errors_dir.is_dir():
        loaders.append(FileSystemLoader(str(custom_errors_dir)))

    # Built-in shared templates (error pages, email templates)
    if SHARED_DIR.exists():
        loaders.append(FileSystemLoader(str(SHARED_DIR)))

    from specivo.web.clients_navigation import clients_navigation_context
    from specivo.web.project_navigation import project_navigation_context
    from specivo.web.requests_navigation import requests_navigation_context

    templates = Jinja2Templates(
        directory=str(TEMPLATES_DIR / "default"),
        context_processors=[
            _active_timer_context,
            _header_notifications_context,
            _search_engine_context,
            project_navigation_context,
            clients_navigation_context,
            requests_navigation_context,
        ],
    )
    templates.env.loader = ChoiceLoader(loaders)

    # i18n: install gettext callables for {% trans %} support
    from specivo.core.i18n import gettext, ngettext, pgettext

    templates.env.add_extension("jinja2.ext.i18n")
    templates.env.install_gettext_callables(gettext, ngettext, pgettext=pgettext)  # type: ignore[attr-defined]  # added by the i18n extension
    # The active request locale, for <html lang> (read by the frontend's
    # Intl date formatting) and anything else that needs the language code.
    from specivo.core.i18n import get_locale

    templates.env.globals["current_locale"] = get_locale

    # Brand name — from DB setting, available in all templates
    templates.env.globals["brand_name"] = _brand_name

    # The URL prefix (STEALTH_PREFIX), "" when none is set. Every root-relative
    # URL a template writes starts with it: href="{{ base }}/projects/". An
    # application path held in a variable goes through the ``prefixed`` filter
    # (or is written as {{ base }}{{ path }}). scripts/check_static_rules.py
    # fails on a root-relative URL in a template that does neither.
    templates.env.globals["base"] = BASE_PATH
    templates.env.filters["prefixed"] = _prefixed_filter

    # Bundled avatar icons of built-in system accounts, for the avatar macro
    from specivo.core.constants import SYSTEM_AVATAR_ICONS

    templates.env.globals["system_avatar_icons"] = SYSTEM_AVATAR_ICONS

    # Plugin assets — module-level lists populated by setup_plugin_assets()
    templates.env.globals["plugin_css_files"] = _plugin_css_files
    templates.env.globals["plugin_js_files"] = _plugin_js_files

    # Versioned static filenames for cache busting
    templates.env.globals["versioned"] = _versioned_assets

    # Debug mode and version — for footer display
    templates.env.globals["debug"] = settings.debug
    templates.env.globals["app_version"] = settings.version

    # Git commit hash (debug only, resolved once at import time)
    templates.env.globals["git_commit"] = _git_commit if settings.debug else ""

    # Markdown filters — both bind to the shared renderer in
    # specivo.services.markdown_service so saved-content rendering and the
    # editor preview endpoint cannot drift.
    from specivo.services.markdown_service import (
        render_plain_markdown,
        render_wiki_markdown,
    )

    templates.env.filters["markdown"] = render_plain_markdown

    # wiki_markdown is a context filter so it can read the per-request set of
    # validated issue references (``known_issue_refs``) placed in the template
    # context by page handlers. When absent, every KEY-123 token is linked
    # (original behaviour); when present, only existing/previously-existing refs
    # are linked. See IssueService.resolve_known_issue_refs.
    # Likewise, without an explicit ``attachment_map`` argument the filter uses
    # the ``attachment_map`` in the context: the filenames the reader may open
    # on the page's issue or project (AttachmentService.build_*_attachment_map).
    # With neither, no bare filename is resolved. ``wiki_link_keys``: see resolve_wiki_link_keys.
    from jinja2 import pass_context

    @pass_context
    def _wiki_markdown_filter(ctx, text, project_key="", attachment_map=None):
        return render_wiki_markdown(
            text,
            project_key,
            attachment_map if attachment_map is not None else ctx.get("attachment_map"),
            known_issue_refs=ctx.get("known_issue_refs"),
            wiki_link_keys=ctx.get("wiki_link_keys"),
        )

    templates.env.filters["wiki_markdown"] = _wiki_markdown_filter

    # Syntax highlighting filter for raw code strings (e.g. SQL debug panel)
    import markupsafe
    from pygments import highlight as _pygments_highlight
    from pygments.formatters import HtmlFormatter as _HtmlFormatter
    from pygments.lexers import SqlLexer as _SqlLexer

    _sql_lexer = _SqlLexer()
    _code_formatter = _HtmlFormatter(nowrap=True)

    def _highlight_sql(text: str) -> markupsafe.Markup:
        return markupsafe.Markup(_pygments_highlight(text or "", _sql_lexer, _code_formatter))  # noqa: S704

    templates.env.filters["highlight_sql"] = _highlight_sql

    # Timeago filter for relative timestamps
    templates.env.filters["timeago"] = _timeago

    # Text colour (dark or white) that reads best on a user-chosen fill
    templates.env.filters["text_on"] = readable_text_on
    templates.env.filters["readable_email"] = readable_email

    # Timezone-aware datetime filters
    templates.env.filters["localtime"] = _localtime
    templates.env.filters["localdt"] = _localdt
    templates.env.filters["localdate"] = _localdate
    # The end of a timed span, with its day when it is not the start's local day
    templates.env.globals["span_end"] = span_end

    # Metadata diff formatting for activity log
    def _format_metadata_diff(old_json: str | None, new_json: str | None) -> list[dict[str, str]]:
        """Parse two metadata JSON blobs and return per-key diffs.

        Returns a list of dicts with keys: ``key``, ``old``, ``new``.
        Only keys that actually changed are included.
        """
        import json as _json

        def _parse(raw: str | None) -> dict:
            if not raw:
                return {}
            try:
                parsed: dict = _json.loads(raw)
            except ValueError, TypeError:
                return {}
            return parsed

        def _truncate(val: object, limit: int = 80) -> str:
            s = _json.dumps(val, separators=(",", ":"), default=str) if not isinstance(val, str) else val
            if len(s) > limit:
                return s[:limit] + "\u2026"
            return s

        old_d = _parse(old_json)
        new_d = _parse(new_json)
        all_keys = sorted(set(old_d) | set(new_d))
        diffs: list[dict[str, str]] = []
        for k in all_keys:
            ov = old_d.get(k)
            nv = new_d.get(k)
            if ov != nv:
                diffs.append(
                    {
                        "key": k,
                        "old": _truncate(ov) if ov is not None else "",
                        "new": _truncate(nv) if nv is not None else "",
                    }
                )
        return diffs

    templates.env.filters["metadata_diff"] = _format_metadata_diff

    from specivo.services.search_engine_service import meta_description

    templates.env.filters["meta_description"] = meta_description
    templates.env.globals["metadata_diff"] = _format_metadata_diff

    # Where the "Sign in" action on an anonymous page points. A context
    # function rather than a per-handler context variable, because the header
    # is included by every page and would otherwise need the value passed
    # through all of them.
    templates.env.globals["sign_in_url"] = _sign_in_url

    # The CSRF token for plain HTML forms that must work without JavaScript
    # (the sign-out forms). Same reason as above for being a context function.
    templates.env.globals["csrf_token"] = _csrf_token

    # Whether the pages that show APP_URL-based URLs for copying (repository
    # hooks, SSO, SCIM) need the warning box of components/app_url_warning.html.
    from specivo.core.app_url import app_url_notice

    templates.env.globals["app_url_notice"] = app_url_notice

    # Whether live updates are on (``REALTIME_ENABLED``), for the
    # <meta name="sp-realtime"> tag base.html writes for signed-in users.
    # A function, so a test that changes the settings sees the change.
    templates.env.globals["realtime_enabled"] = _realtime_enabled

    return templates


def setup_versioned_assets(versioned: dict[str, str]) -> None:
    """Update versioned asset filenames from create_app().

    Called once at startup with the merged esbuild bundle manifests.
    """
    _versioned_assets.update(versioned)


def setup_plugin_assets(plugins: list) -> None:
    """Collect CSS/JS asset URLs from loaded plugins.

    Called from ``create_app()`` after plugin discovery so that
    ``base.html`` can auto-include plugin stylesheets and scripts.
    Mutates module-level lists that ``get_templates()`` references.
    """
    _plugin_css_files.clear()
    _plugin_js_files.clear()
    for plugin in plugins:
        assets = plugin.get_static_assets()
        _plugin_css_files.extend(assets.get("css", []))
        _plugin_js_files.extend(assets.get("js", []))


# Where a user carrying ``must_change_password`` is sent, and the only web
# paths that survive the redirect. Anything else would bounce back here.
#
# The check runs in ``get_current_user_optional``, which every web page and
# partial resolves its user through.
#
# ``/logout/`` resolves no user of its own today, so it is already out of reach
# of this check. It is listed anyway: being able to leave an account whose
# password somebody else chose must not depend on that staying true.
#
# Static files, ``/static/...``, are mounted outside the router and never touch
# this dependency, so the page keeps its CSS and bundles. The form posts to
# ``/api/v1/auth/change-password/``, which the API side exempts.
CHANGE_PASSWORD_PATH = "/my/password/"  # noqa: S105
_PASSWORD_CHANGE_ALLOWED_SUFFIXES = (CHANGE_PASSWORD_PATH, "/logout/")


def redirect_if_password_change_required(request: Request, user: object) -> None:
    """Send a user who must change their password to the page that lets them.

    Raises the 302 ``HTTPException`` the web layer uses for redirects. Returns
    quietly when the flag is not set, or when the request is already for one of
    the pages a forced user is allowed to reach — without that exception the
    change-password page would redirect to itself forever.
    """
    if not getattr(user, "must_change_password", False):
        return

    from specivo.core.app_url import base_path

    sp = base_path()
    path = request.url.path
    if any(path.startswith(sp + suffix) for suffix in _PASSWORD_CHANGE_ALLOWED_SUFFIXES):
        return

    from fastapi import HTTPException

    raise HTTPException(status_code=302, headers={"Location": f"{sp}{CHANGE_PASSWORD_PATH}"})


async def require_user(
    request: Request,
    db: AsyncSession = DB_SESSION,
) -> User:
    """Dependency: return the authenticated user or redirect to login.

    Uses HTTPException with Location header to trigger a 302 redirect
    when the user is not authenticated.

    The redirect to the change-password page is not made here: it belongs to
    ``get_current_user_optional`` below, which every web page goes through —
    most of them without ever calling this dependency.
    """
    from fastapi import HTTPException

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        raise HTTPException(status_code=302, headers={"Location": prefixed(LOGIN_PATH)})
    return user_obj  # type: ignore[return-value]


async def get_current_user_optional(
    request: Request,
    db: AsyncSession,
) -> object | None:
    """Try to resolve the current user from JWT cookie.

    Returns the User model if authenticated, None otherwise.
    Used by web pages that work for both logged-in and anonymous visitors.
    A request with an API key is never signed in here (``specivo.core.security.presents_api_key``).

    Raises a 302 ``HTTPException`` — the redirect the web layer already uses —
    when the resolved user must change their password and the request is not
    for one of the pages that lets them. Returning the user instead would let
    every page that only checks for ``None`` render normally.

    Silent refresh: when the access token has expired but a valid
    ``refresh_token`` cookie is present, the function calls
    ``AuthService.refresh()`` to obtain new tokens.  The new tokens
    are stored on ``request.state.refreshed_tokens`` so the
    ``TokenRefreshMiddleware`` can set the cookies on the response.
    """
    from specivo.core.exceptions import AppError
    from specivo.core.redis import SERVICE_BUSY
    from specivo.core.security import authenticate_request, presents_api_key

    if presents_api_key(request):
        return None
    try:
        # The forced password-change gate is off here on purpose. It answers
        # with 403, which this function would read as "not signed in" and turn
        # into a redirect to the login page — where an already-signed-in user
        # has nothing to do. The web layer needs the resolved user so it can
        # send it to the change-password page instead; see ``require_user``.
        user_obj = await authenticate_request(request, db, enforce_password_change=False)
    except AppError as exc:
        if exc.code == SERVICE_BUSY:
            raise  # a busy server (503) is not an anonymous visitor
        # A refusal (invalid/revoked token, locked account; silent refresh already
        # tried) renders the page as anonymous. Any other error propagates.
        return None

    # Per-user locale override: the LocaleMiddleware runs before auth, so the
    # user's saved language preference is not yet known when it activates a
    # locale. Now that the authenticated user is resolved, re-activate their
    # preferred language so it wins over the middleware-detected default. The
    # middleware's `finally: deactivate()` still resets the contextvar after
    # the request completes.
    user_language = getattr(user_obj, "language", None)
    if user_language:
        from specivo.core.i18n import activate
        from specivo.core.locales import get_available_locales

        if user_language in get_available_locales():
            activate(user_language)

    # Last check, and the reason it is here rather than in ``require_user``:
    # only a handful of pages use that dependency. Every other page — issues,
    # wiki, projects, sprints, the dashboard — resolves its user through this
    # function and redirects to /login/ itself, so this is the one place a
    # forced password change can be enforced across the whole web surface.
    redirect_if_password_change_required(request, user_obj)

    await load_active_timer(request, db, user_obj)
    await load_header_notifications(request, db, user_obj)
    from specivo.web.project_navigation import load_project_navigation_for_path

    await load_project_navigation_for_path(request, db, user_obj)
    from specivo.web.clients_navigation import load_clients_navigation

    await load_clients_navigation(request, db, user_obj)
    from specivo.web.requests_navigation import load_requests_navigation

    await load_requests_navigation(request, db, user_obj)
    return user_obj


def renders_full_page(request: Request) -> bool:
    """Whether the response is a full page (header, sidebar): a ``GET`` that is not an htmx request.

    Everything the page frame needs (the timer, the bell, the project
    sidebar) is loaded only then; other methods and htmx partials skip the
    queries. A form that answers a ``POST`` with the page again (a 422
    re-render) shows the frame without them, unless it asks for them with
    ``page_frame.load_for_answer``.
    """
    return request.method == "GET" and not request.headers.get("hx-request")


# ---------------------------------------------------------------------------
# The running timer in the page header
# ---------------------------------------------------------------------------

# Where ``load_active_timer`` leaves the signed-in user's running timer (a
# ``TimerSummary``, or None) for ``_active_timer_context``.
ACTIVE_TIMER_STATE_KEY = "active_timer"


async def load_active_timer(request: Request, db: AsyncSession, user: object, *, answer: bool = False) -> None:
    """Load *user*'s running timer for the page header, once per request.

    Called from ``get_current_user_optional``, which every signed-in page goes
    through. Only full page loads need it: other methods and htmx partials do
    not render the header, so they skip the query. The context processor
    ``_active_timer_context`` hands the result to every template as
    ``active_timer``. *answer*: a ``POST`` that answers with a page (``page_frame.load_for_answer``).
    """
    if not (answer or renders_full_page(request)):
        return
    if hasattr(request.state, ACTIVE_TIMER_STATE_KEY):
        return
    from specivo.services.time_entry_timers import TimeEntryTimerService

    summary = await TimeEntryTimerService().timer_summary(db, user)  # type: ignore[arg-type]
    setattr(request.state, ACTIVE_TIMER_STATE_KEY, summary)


# ---------------------------------------------------------------------------
# The notification bell in the page header
# ---------------------------------------------------------------------------

# Where ``load_header_notifications`` leaves the bell's state (a
# ``HeaderNotifications``) for ``_header_notifications_context``.
HEADER_NOTIFICATIONS_STATE_KEY = "header_notifications"


@dataclass(frozen=True, slots=True)
class HeaderNotifications:
    """What the bell in the page header needs: the unread count and the user's announcement setting."""

    unread: int
    live_announcements: bool


async def load_header_notifications(request: Request, db: AsyncSession, user: object, *, answer: bool = False) -> None:
    """Count *user*'s unread notifications for the header bell, once per full page load.

    The same guard as ``load_active_timer``: only a ``GET`` that is not an htmx
    request renders the header, so everything else skips the query (one
    grouped ``count`` on the user's own rows; the meetings rule costs more only
    when some unread row is about a meeting, ``NotificationStore.counts``). The bell's badge is therefore right
    without JavaScript on every signed-in page; the component keeps it current
    from there. *answer*: as for ``load_active_timer``.
    """
    if not (answer or renders_full_page(request)):
        return
    if hasattr(request.state, HEADER_NOTIFICATIONS_STATE_KEY):
        return
    from specivo.services.notification_preferences import live_announcements
    from specivo.services.notification_service import NotificationService

    unread = await NotificationService().unread_count(db, user)  # type: ignore[arg-type]
    state = HeaderNotifications(unread=unread, live_announcements=live_announcements(user))  # type: ignore[arg-type]
    setattr(request.state, HEADER_NOTIFICATIONS_STATE_KEY, state)


def header_notifications_unread(request: Request) -> int | None:
    """The unread count ``load_header_notifications`` found for this request, or None when it did not count.

    A page that would mark notifications read can skip that write when this
    is 0: there is nothing unread to mark.
    """
    state = getattr(request.state, HEADER_NOTIFICATIONS_STATE_KEY, None)
    return None if state is None else int(state.unread)


def header_notifications_read(request: Request, count: int) -> None:
    """Take *count* rows the page just marked read off the header's unread count.

    For a page that marks notifications read after ``load_header_notifications``
    has counted them (the issue page does, for the issue's rows), so its badge
    does not show rows the same response already read.
    """
    state = getattr(request.state, HEADER_NOTIFICATIONS_STATE_KEY, None)
    if state is None or count <= 0:
        return
    setattr(request.state, HEADER_NOTIFICATIONS_STATE_KEY, replace(state, unread=max(0, state.unread - count)))


def _header_notifications_context(request: Request) -> dict[str, object]:
    """Template context processor: ``header_notifications`` for the bell (None when not loaded).

    Named apart from any page variable on purpose: a context processor's keys
    override the page's own context.
    """
    return {"header_notifications": getattr(request.state, HEADER_NOTIFICATIONS_STATE_KEY, None)}


def _realtime_enabled() -> bool:
    from specivo.core.config import get_settings

    return get_settings().realtime_enabled


def _active_timer_context(request: Request) -> dict[str, object]:
    """Template context processor: ``active_timer`` for the page header (None without one)."""
    return {"active_timer": getattr(request.state, ACTIVE_TIMER_STATE_KEY, None)}


# ---------------------------------------------------------------------------
# Anonymous web reading
# ---------------------------------------------------------------------------

# The web pages that may be served to a visitor without an account, as the
# path templates FastAPI registers them under.
#
# This is the whole surface anonymous browsing has, and it is the web mirror
# of ``specivo.core.security.ANONYMOUS_READ_ROUTES``: a page joins it by being
# written here *and* by depending on ``get_web_reader``, and the contract test
# in ``tests/integration/test_anonymous_route_contract.py`` fails when the two
# disagree.
#
# What is deliberately absent is as much of the decision as what is present:
# the dashboard, sprints, the backlog, the roadmap, versions, time entries,
# recurring patterns, project settings, the wiki page list, history, diffs and
# the trash, every form and every htmx partial. The wiki index is here only
# because it is a redirect to the home page — without it the "Wiki" link on a
# project people can read would send them to the login screen.
ANONYMOUS_WEB_ROUTES: frozenset[str] = frozenset(
    {
        "/projects/",
        "/projects/{key}/",
        "/projects/{project_key}/issues/",
        "/issue/{issue_ref}/",
        "/imported/{system}/{ref:path}/",
        "/projects/{project_key}/wiki/",
        "/projects/{project_key}/wiki/{slug}/",
        "/search/",
        # Copies of external images on those pages (copy mode); the key proves the reader saw the page.
        "/external-images/{key}/",
    }
)

# Where a refused visitor is sent: the application path, which every redirect
# sends through ``prefixed`` (it adds the stealth prefix, when one is set).
LOGIN_PATH = "/login/"


def _current_path(request: Request) -> str:
    """The path and query the visitor asked for, as a single relative URL."""
    path = request.url.path
    return f"{path}?{request.url.query}" if request.url.query else path


def login_url_for(target: str) -> str:
    """The login URL that returns a visitor to *target* once they sign in."""
    destination = safe_next_path(target)
    if not destination:
        return prefixed(LOGIN_PATH)
    return f"{prefixed(LOGIN_PATH)}?next={quote(destination, safe='')}"


@pass_context
def _csrf_token(ctx) -> str:
    """Template global: the CSRF token to embed in a form's ``csrf_token`` field.

    ``CSRFMiddleware`` puts the token on ``request.state``: the valid cookie the
    browser sent, or the new one it sets on this response. Either way it
    matches the cookie the browser will hold when the form is submitted.
    """
    from specivo.core.middleware import CSRF_STATE_KEY

    request = ctx.get("request")
    if request is None:
        return ""
    return str(getattr(request.state, CSRF_STATE_KEY, "") or "")


def redirect_to(url: str, status_code: int = 302) -> RedirectResponse:
    """Redirect within this site. Invalid destinations land at the application root."""
    return RedirectResponse(redirect_destination(url), status_code=status_code)


def login_redirect(request: Request) -> RedirectResponse:
    """Send a visitor without a session to the login page, and back here after it.

    Only a full page fetched with GET comes back: returning to a form's POST
    URL would fail, and an htmx partial (``/partials/...``) is a fragment,
    not a page. Those go to the login page alone, as before.
    """
    path = request.url.path
    if request.method != "GET" or "/partials/" in path:
        return RedirectResponse(prefixed(LOGIN_PATH), status_code=302)
    return RedirectResponse(login_url_for(_current_path(request)), status_code=302)


@pass_context
def _sign_in_url(ctx) -> str:
    """Template global: the login URL that comes back to the current page.

    A context function so templates can call it as ``sign_in_url()`` without
    every handler having to put the value in its context.
    """
    request = ctx.get("request")
    if request is None:
        return prefixed(LOGIN_PATH)
    return login_url_for(_current_path(request))


def refuse_anonymous_web(request: Request) -> Response:
    """The one refusal every allowlisted web page produces.

    A redirect to the login page, and nothing else. It is returned for a
    project that does not exist, one that is private, one that is not opted in,
    one that is archived, an issue the visitor may not see, a permission the
    project did not grant, credentials that failed, and an instance whose
    switch is off — so comparing responses tells a visitor nothing about which
    projects exist or why a page was withheld.

    The response is a pure function of the URL that was asked for: the only
    part that varies is ``next``, which echoes back what the visitor typed.
    That is what makes the refusals comparable at all, and it is why the cache
    headers are set here rather than left to
    ``AnonymousResponseHeadersMiddleware``. The middleware only marks responses
    that resolved to the anonymous principal, so with the switch off a refusal
    would arrive without them — and a shared cache header would then be enough
    to tell a switched-off instance from a project that refused.
    """
    from fastapi.responses import RedirectResponse

    response = RedirectResponse(login_url_for(_current_path(request)), status_code=302)
    setattr(request.state, ANONYMOUS_READER_STATE_KEY, False)
    setattr(request.state, ROBOTS_STATE_KEY, None)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie, Authorization"
    return response


async def get_web_reader(
    request: Request,
    response: Response,
    db: AsyncSession = DB_SESSION,
) -> AsyncGenerator[object | None]:
    """Dependency: the signed-in user, the anonymous principal, or nothing.

    The web counterpart of ``specivo.core.security.get_reader``, and a thin one
    on purpose: the rules that decide what an anonymous visitor is subject to
    live in ``anonymous_read_scope``, which both dependencies share, so the
    pages cannot end up more permissive than the API.

    Three cases, and the middle one is the point:

    - **Credentials present** — resolved by ``get_current_user_optional``,
      exactly as every page already resolved them, with the forced
      password-change redirect and the per-user locale it performs. A
      credential that fails resolves to ``None`` here, never to the anonymous
      principal: a visitor whose session expired is asked to sign in again
      rather than quietly shown the public half of the site while believing
      they are signed in.
    - **No credentials at all** — the anonymous principal, but only while the
      instance switch is on and the row exists.
    - **Neither** — ``None``, which every handler turns into
      :func:`refuse_anonymous_web`.

    Handlers receive ``None`` rather than an exception so the refusal stays a
    returned ``RedirectResponse``, which is how the web layer has always
    refused; nothing about a page outside this allowlist changes.
    """
    from specivo.core.security import (
        anonymous_read_scope,
        has_credentials,
        resolve_anonymous_principal,
    )

    if has_credentials(request):
        yield await get_current_user_optional(request, db)
        return

    try:
        anonymous = await resolve_anonymous_principal(db)
    except Exception:
        # Fail closed. Resolving the principal reads the instance switch from
        # the database, and a request that cannot establish whether anonymous
        # access is switched on must not be served as though it were: the
        # visitor gets the same refusal an instance with the switch off
        # produces. Refusing on this path costs an unauthenticated visitor a
        # login screen; guessing could publish a project nobody opted in.
        logger.warning("Could not resolve anonymous access; refusing the request", exc_info=True)
        anonymous = None

    if anonymous is None:
        yield None
        return

    await _mark_for_search_engines(request, db)
    async with anonymous_read_scope(request, response, db):
        yield anonymous


# The page whose results are never indexed, however public: its URL space is
# every query anyone can type.
_SEARCH_PAGE_PATH = "/search/"


async def _mark_for_search_engines(request: Request, db: AsyncSession) -> None:
    """Let search engines index this anonymous page, when the instance allows it.

    Called only for a request already resolved to the anonymous principal,
    so the page can only ever be one of ``ANONYMOUS_WEB_ROUTES``. The mark is
    a request, not a decision: ``robots_tag_for`` honours it only for a 200
    that is still flagged anonymous, so every refusal on the way (a private
    issue, a project not opted in, a wiki in an issues-only project) keeps
    ``noindex``.

    The search page, and any page reached with a query string (filters,
    sorting, paging), may be followed but is not indexed, so crawlers do not
    index an endless set of URLs for the same content.
    """
    from specivo.services.search_engine_service import is_indexing_enabled

    try:
        enabled = await is_indexing_enabled(db)
    except Exception:
        logger.warning("Could not read the search engine indexing setting; keeping noindex", exc_info=True)
        return
    if not enabled:
        return
    follow_only = bool(request.url.query) or strip_base(request.url.path) == _SEARCH_PAGE_PATH
    setattr(request.state, ROBOTS_STATE_KEY, ROBOTS_NOINDEX_FOLLOW if follow_only else ROBOTS_INDEX)


def _search_engine_context(request: Request) -> dict[str, object]:
    """Template context processor: ``canonical_url`` for a page search engines may index (None otherwise)."""
    state = request.state
    if (
        getattr(state, ROBOTS_STATE_KEY, None) != ROBOTS_INDEX
        or getattr(state, ANONYMOUS_READER_STATE_KEY, None) is not True
    ):
        return {"canonical_url": None}
    from specivo.core.config import get_settings

    return {"canonical_url": f"{get_settings().app_url.rstrip('/')}{request.url.path}"}


# ---------------------------------------------------------------------------
# Shared reader dependencies: the signed-in user, and the project or issue
# named in the URL that they may read
# ---------------------------------------------------------------------------

PROJECT_NOT_FOUND = "Project not found"
ISSUE_NOT_FOUND = "Issue not found"
PERMISSION_DENIED = "Permission denied"


async def require_web_user(request: Request, db: AsyncSession = DB_SESSION) -> User:
    """Dependency: the signed-in user, or a redirect to log in and come back (:func:`login_redirect`).

    The page counterpart of ``require_user``: a GET of a full page returns to
    it after login, a form POST or an htmx partial goes to the bare login
    page. Resolving the user through :func:`get_current_user_optional` keeps
    its side effects (the user's locale, the forced password change, the
    header timer).
    """
    from fastapi import HTTPException

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        raise HTTPException(status_code=302, headers={"Location": login_redirect(request).headers["location"]})
    return user_obj  # type: ignore[return-value]


WebUser = Annotated[User, Depends(require_web_user)]


async def _require_permission(
    request: Request, db: AsyncSession, user: User, project: Project, permission: str | None
) -> None:
    from fastapi import HTTPException

    from specivo.services.permission_service import check_permission

    if permission is not None and not await check_permission(user, project.id, permission, db, request=request):
        raise HTTPException(status_code=403, detail=PERMISSION_DENIED)


async def readable_project(db: AsyncSession, user: User, key: str) -> Project:
    """The project *key* names (a retired key too), if *user* may reach it; else a 404.

    A key that names nothing and a project the user cannot reach get the same
    answer, which never names the stored key: echoing it would tell an outsider
    that a private project exists, or what a retired key was renamed to.
    """
    from fastapi import HTTPException

    from specivo.core.exceptions import NotFoundError
    from specivo.services.project_service import ProjectService

    projects = ProjectService()
    try:
        project = await projects.get_by_key(db, key)
        await projects.require_project_access(db, project, user)
    except NotFoundError:
        raise HTTPException(status_code=404, detail=PROJECT_NOT_FOUND) from None
    return project


class ProjectReader:
    """Dependency: the project in the URL's ``{project_key}`` that the signed-in user may read.

    Signed out: :func:`require_web_user`'s redirect. Unknown or unreachable:
    404 (:func:`readable_project`). With *permission*, a reachable project
    where the user lacks it: 403.
    """

    def __init__(self, permission: str | None = None) -> None:
        self.permission = permission

    async def __call__(
        self, request: Request, project_key: str, user: WebUser, db: AsyncSession = DB_SESSION
    ) -> Project:
        project = await readable_project(db, user, project_key)
        await _require_permission(request, db, user, project, self.permission)
        return project


class ProjectReaderByKey(ProjectReader):
    """:class:`ProjectReader` for routes whose path names the key ``{key}``."""

    async def __call__(self, request: Request, key: str, user: WebUser, db: AsyncSession = DB_SESSION) -> Project:
        return await super().__call__(request, key, user, db)


#: The ``{project_key}`` project the signed-in user may read.
ProjectForReader = Annotated[Project, Depends(ProjectReader())]
#: The ``{key}`` project the signed-in user may read.
ProjectByKeyForReader = Annotated[Project, Depends(ProjectReaderByKey())]


class ReaderIssue(NamedTuple):
    project: Project
    issue: Issue


async def readable_issue(db: AsyncSession, user: User, issue_ref: str) -> ReaderIssue:
    """The issue *issue_ref* names, with its project, if *user* may see it; else a 404.

    The issue is loaded with its relations. A reference that names nothing, an
    issue the user may not see and an unreachable project are all 404.
    """
    from fastapi import HTTPException

    from specivo.core.exceptions import NotFoundError
    from specivo.models.project import Project
    from specivo.services.issue_service import IssueService
    from specivo.services.project_service import ProjectService

    try:
        issue = await IssueService().get_by_display_key_with_relations(db, issue_ref, user=user)
        # The issue's own project, loaded with it: no second lookup by key.
        project = await db.get(Project, issue.project_id)
        if project is None:
            raise NotFoundError(ISSUE_NOT_FOUND)
        await ProjectService().require_project_access(db, project, user)
    except NotFoundError:
        raise HTTPException(status_code=404, detail=ISSUE_NOT_FOUND) from None
    return ReaderIssue(project, issue)


async def issue_for_reader(
    request: Request, issue_ref: str, user: WebUser, db: AsyncSession = DB_SESSION
) -> ReaderIssue:
    """Dependency: the issue in the URL's ``{issue_ref}`` (and its project) that the signed-in user may see.

    Signed out: :func:`require_web_user`'s redirect. Unknown or not visible:
    404 (:func:`readable_issue`). Permission checks stay in the route: the
    routes that check one do it without auditing the refusal. A full page
    load also gets the project's sidebar entries (``load_project_navigation``).
    """
    from specivo.web.project_navigation import load_project_navigation

    found = await readable_issue(db, user, issue_ref)
    await load_project_navigation(request, db, user, found.project)
    return found


#: The ``{issue_ref}`` issue the signed-in user may see.
IssueForReader = Annotated[ReaderIssue, Depends(issue_for_reader)]
