"""The instance policy for images that Markdown loads from other sites.

An image on another site tells that site who reads the page (address,
browser, time), so by default Specivo shows a link to it instead of loading
it (``blocked``). An administrator may name sites whose images load inline
(``allowlist``); the Content-Security-Policy ``img-src`` then lists exactly
those sites, and images from anywhere else still get the link. In ``copy``
mode the worker downloads every other image once and Specivo serves its copy
(``specivo.services.external_image_copies``), so readers never contact the
other site; the listed sites still load directly.

The policy is one instance setting, a JSON object ``{"mode": ..., "sites":
[...]}``. ``mode`` is an enum that can grow (copying images into Specivo is
planned as a third mode); a value this code does not know reads as
``blocked``. The site list is kept while the mode is ``blocked``, so turning
the allowlist off and on again does not lose it.

Every worker keeps the policy it read for at most :data:`TTL_SECONDS`. The
worker that saves a change drops its copy at once; the others follow within
that time. One request uses one snapshot for both the page it renders and
the CSP header it sends (:func:`use_policy`), so the two always agree.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

import idna
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from specivo.core.config import get_settings
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.models.setting import Setting
from specivo.models.user import User
from specivo.services.api_key_scope import is_global_admin
from specivo.services.browser_session import require_browser_session
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.settings_service import lock_settings_writes

logger = logging.getLogger(__name__)

SETTING_KEY = "external_images"
# How many sites the allowlist may hold: each one goes into every page's CSP header.
MAX_SITES = 50
# The longest entry read: a scheme, a full-length host name and a port.
MAX_SITE_LENGTH = 300
# How many refused entries one answer names; the rest are counted.
MAX_ERRORS_SHOWN = 10
# How long a worker keeps the policy it read before reading the setting again.
TTL_SECONDS = 30.0

_DEFAULT_PORTS = {"http": 80, "https": 443}
_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
_HOST_RE = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")


class ExternalImagesMode(StrEnum):
    """What happens to an image from another site."""

    BLOCKED = "blocked"
    ALLOWLIST = "allowlist"
    # Specivo downloads the image once (in the worker, never in a request) and serves its copy;
    # images from the listed sites still load from there.
    COPY = "copy"


class SiteError(ValueError):
    """A site entry that cannot go on the allowlist; the message says why, for the administrator."""


@dataclass(frozen=True, order=True)
class AllowedSite:
    """One allowlist entry: a scheme, a host (``*.`` for its subdomains) and an optional port."""

    scheme: str
    host: str
    port: int | None = None

    @property
    def source(self) -> str:
        """The entry as written in the setting and in the CSP header (``https://i.example.com:8443``)."""
        port = f":{self.port}" if self.port is not None else ""
        return f"{self.scheme}://{self.host}{port}"

    def matches(self, scheme: str, host: str, port: int) -> bool:
        """Whether an image at *scheme*://*host*:*port* loads under this entry, as CSP decides it.

        An ``http`` entry also takes ``https`` (CSP lets a scheme upgrade); a
        ``*.`` entry takes its subdomains, not the bare domain; no port means
        the default port of the image's scheme.
        """
        if scheme != self.scheme and not (self.scheme == "http" and scheme == "https"):
            return False
        if port != (self.port if self.port is not None else _DEFAULT_PORTS[scheme]):
            return False
        if self.host.startswith("*."):
            return host.endswith(self.host[1:])
        return host == self.host


@dataclass(frozen=True)
class ExternalImagesPolicy:
    mode: ExternalImagesMode = ExternalImagesMode.BLOCKED
    sites: tuple[AllowedSite, ...] = ()

    @property
    def active_sites(self) -> tuple[AllowedSite, ...]:
        """The sites whose images load: the list in ``allowlist`` mode, none otherwise."""
        return self.sites if self.mode is not ExternalImagesMode.BLOCKED else ()

    def csp_sources(self) -> tuple[str, ...]:
        """The ``img-src`` sources this policy adds to ``'self' data:``."""
        return tuple(site.source for site in self.active_sites)

    def allows(self, url: str) -> bool:
        """Whether the image at the absolute http(s) *url* (as :func:`external_target` gives it) loads inline."""
        sites = self.active_sites
        if not sites:
            return False
        try:
            parts = urlsplit(url)
            port = parts.port if parts.port is not None else _DEFAULT_PORTS[parts.scheme]
            host = _ascii_host(parts.hostname or "")
        except ValueError, KeyError, UnicodeError, idna.IDNAError:
            return False
        return any(site.matches(parts.scheme, host, port) for site in sites)

    def to_json(self) -> str:
        return json.dumps({"mode": self.mode.value, "sites": [site.source for site in self.sites]})


BLOCKED = ExternalImagesPolicy()


def _ascii_host(host: str) -> str:
    """*host* as browsers send it: UTS-46 mapped and punycoded, without a trailing dot."""
    host = host.rstrip(".")
    return host if host.isascii() else idna.encode(host, uts46=True).decode("ascii")


def own_origin() -> str | None:
    """This instance's public URL (``APP_URL``): images on it are this site's."""
    try:
        return get_settings().app_url
    except ValueError:  # unconfigured: no absolute URL is this instance's
        return None


def external_target(src: str, own_origin: str | None) -> str | None:
    """The absolute URL an ``<img src>`` loads from another site, or None when it loads from this one.

    Relative URLs and URLs on *own_origin* (this instance) are this site's.
    Browsers read a backslash as a slash and drop tabs and line breaks, so
    ``/\\host/x.png`` and ``//host/x.png`` are other sites too (given the
    ``https:`` scheme here). Any other scheme gives ``""``: another site, with
    no URL safe to link to.
    """
    cleaned = re.sub(r"[\t\n\r]", "", src).strip(
        "\x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f"
        "\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f "
    )
    cleaned = cleaned.replace("\\", "/")
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    if not parts.scheme and not parts.netloc:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.netloc:
        return ""
    if own_origin and _origin(cleaned) == _origin(own_origin):
        return None
    return cleaned


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        port = parts.port if parts.port is not None else _DEFAULT_PORTS[scheme]
        return scheme, _ascii_host(parts.hostname or ""), port
    except ValueError, KeyError, UnicodeError, idna.IDNAError:
        return None


def parse_site(text: str) -> AllowedSite:
    """Read one allowlist entry, such as ``https://i.example.com`` or ``https://*.example.com``.

    Raises :class:`SiteError` for anything that is not a site: no scheme or
    one other than http(s), a path, a query, a user name, ``*`` alone, a
    wildcard over a whole top-level domain or in the middle of a name.
    """
    value = text.strip()
    match = re.fullmatch(r"(?i)(https?)://([^/?#@\s]+)/?", value)
    if match is None:
        raise SiteError(
            _("%(value)s is not a site. Write the scheme and the host only, like https://images.example.com.")
            % {"value": value}
        )
    scheme, authority = match[1].lower(), match[2].lower()
    host, _sep, port_text = authority.rpartition(":") if ":" in authority else (authority, "", "")
    port = _port(port_text, value) if port_text or _sep else None
    _check_host(host, value)
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    return AllowedSite(scheme, host, port)


def _port(text: str, value: str) -> int:
    if re.fullmatch(r"[0-9]{1,5}", text) is None or not 0 < int(text) < 65536:
        raise SiteError(_("%(value)s has an invalid port.") % {"value": value})
    return int(text)


def _check_host(host: str, value: str) -> None:
    name = host.removeprefix("*.")
    if "*" in name or not name:
        raise SiteError(
            _("%(value)s: a wildcard may only stand for the subdomains of a site, as in https://*.example.com.")
            % {"value": value}
        )
    if host.startswith("*.") and name.count(".") < 1:
        raise SiteError(
            _("%(value)s would allow images from a whole top-level domain. Name the site.") % {"value": value}
        )
    try:
        ipaddress.IPv4Address(name)
    except ValueError:
        if _HOST_RE.fullmatch(name) is None:
            raise SiteError(_("%(value)s does not name a valid host.") % {"value": value}) from None
    else:
        if host.startswith("*."):
            raise SiteError(_("%(value)s does not name a valid host.") % {"value": value})


@dataclass(frozen=True)
class ParsedSites:
    sites: tuple[AllowedSite, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


def parse_sites(text: str) -> ParsedSites:
    """Read the allowlist as typed: one site per line (commas and spaces separate too), duplicates dropped."""
    sites: list[AllowedSite] = []
    errors: list[str] = []
    for entry in re.split(r"[\s,]+", text or ""):
        if not entry:
            continue
        try:
            if len(entry) > MAX_SITE_LENGTH:
                raise SiteError(_("An entry is longer than %(count)d characters.") % {"count": MAX_SITE_LENGTH})
            site = parse_site(entry)
        except SiteError as error:
            errors.append(str(error) if len(errors) < MAX_ERRORS_SHOWN else "")
            continue
        if site not in sites:
            sites.append(site)
    hidden = errors.count("")
    errors = [error for error in errors if error]
    if hidden:
        errors.append(
            ngettext("%(count)d more entry is not a site.", "%(count)d more entries are not sites.", hidden)
            % {"count": hidden}
        )
    if len(sites) > MAX_SITES:
        errors.append(_("The list may hold at most %(count)d sites.") % {"count": MAX_SITES})
    return ParsedSites(tuple(sites), tuple(errors), tuple(_site_warnings(sites)))


def _site_warnings(sites: list[AllowedSite]) -> list[str]:
    warnings = []
    for site in sites:
        if site.scheme == "http":
            warnings.append(
                _(
                    "%(site)s is plain http: readers on https pages get a mixed-content warning,"
                    " and the image can be altered on its way."
                )
                % {"site": site.source}
            )
        if site.host.startswith("*."):
            warnings.append(
                _(
                    "%(site)s allows every subdomain of %(domain)s. If others can create subdomains there"
                    " (cloud storage, hosted pages), anyone can serve images from it; prefer exact hosts."
                )
                % {"site": site.source, "domain": site.host[2:]}
            )
    return warnings


def policy_from_input(mode: str, sites_text: str) -> tuple[ExternalImagesPolicy | None, ParsedSites]:
    """The policy an administrator asked for, or None with the reasons in ``errors``.

    *mode* is an :class:`ExternalImagesMode` value; *sites_text* the
    allowlist as typed (see :func:`parse_sites`). The list is checked and kept
    in every mode, so a typo is caught even while images are blocked.
    """
    parsed = parse_sites(sites_text)
    try:
        chosen = ExternalImagesMode(mode)
    except ValueError:
        parsed = ParsedSites(parsed.sites, (*parsed.errors, _("Choose what happens to images from other sites.")), ())
        return None, parsed
    if chosen is ExternalImagesMode.ALLOWLIST and not parsed.sites and not parsed.errors:
        parsed = ParsedSites((), (_("Name at least one site, or block images from other sites."),), ())
    if parsed.errors:
        return None, parsed
    return ExternalImagesPolicy(chosen, parsed.sites), parsed


def policy_from_setting(raw: str | None) -> ExternalImagesPolicy:
    """The policy a stored setting value describes; anything unreadable reads as :data:`BLOCKED`.

    An entry that no longer passes :func:`parse_site` is left out, never
    allowed: a hand-edited value cannot widen the CSP.
    """
    try:
        data = json.loads(raw) if raw else {}
        entries = data.get("sites") or []
    except ValueError, TypeError, AttributeError:
        return BLOCKED
    try:
        mode = ExternalImagesMode(data.get("mode", ExternalImagesMode.BLOCKED))
    except ValueError, TypeError:  # a mode of a later version: blocked, keeping its list
        mode = ExternalImagesMode.BLOCKED
    sites: list[AllowedSite] = []
    for entry in entries[:MAX_SITES] if isinstance(entries, list) else ():
        try:
            site = parse_site(str(entry)[:MAX_SITE_LENGTH])
        except SiteError:
            continue
        if site not in sites:
            sites.append(site)
    return ExternalImagesPolicy(mode, tuple(sites))


# ---------------------------------------------------------------------------
# The worker's copy, and the snapshot of the current request
# ---------------------------------------------------------------------------

# How long a worker that could not read the setting serves the blocked policy before trying again.
RETRY_SECONDS = 5.0

_cached: ExternalImagesPolicy | None = None
_expires_at = 0.0
_current: ContextVar[ExternalImagesPolicy] = ContextVar("external_images_policy", default=BLOCKED)


async def read_policy(session: AsyncSession) -> ExternalImagesPolicy:
    """The stored policy, read from the database."""
    raw = await session.scalar(select(Setting.value).where(Setting.key == SETTING_KEY))
    return policy_from_setting(raw)


def fresh_cached_policy() -> ExternalImagesPolicy | None:
    """This worker's copy of the policy if it is younger than :data:`TTL_SECONDS`, else None."""
    if _cached is not None and time.monotonic() < _expires_at:
        return _cached
    return None


async def cached_policy(session: AsyncSession) -> ExternalImagesPolicy:
    """The policy, from this worker's copy when it is fresh, else read again."""
    policy = fresh_cached_policy()
    if policy is None:
        policy = await read_policy(session)
        keep_policy(policy)
    return policy


def keep_policy(policy: ExternalImagesPolicy, seconds: float | None = None) -> None:
    """Make *policy* this worker's copy for *seconds* (:data:`TTL_SECONDS`), as just read or just saved."""
    global _cached, _expires_at
    _cached, _expires_at = policy, time.monotonic() + (TTL_SECONDS if seconds is None else seconds)


def invalidate_policy() -> None:
    """Drop this worker's copy, so the next request reads the setting again."""
    global _cached
    _cached = None


def use_policy(policy: ExternalImagesPolicy) -> Token[ExternalImagesPolicy]:
    """Make *policy* the one Markdown rendering follows until :func:`reset_policy`."""
    return _current.set(policy)


def reset_policy(token: Token[ExternalImagesPolicy]) -> None:
    _current.reset(token)


def current_policy() -> ExternalImagesPolicy:
    """The policy of the current request; :data:`BLOCKED` outside one (tasks, scripts)."""
    return _current.get()


def widens(old: ExternalImagesPolicy, new: ExternalImagesPolicy) -> bool:
    """Whether *new* loads images from a site *old* did not, or adds a site to the list in any mode.

    A site added while images are blocked counts too: the list is kept, so a
    later switch to the allowlist would turn on sites its author never saw added.
    Turning copying on counts as well: from then on the server fetches from
    any site an author names.
    """
    copies_now = new.mode is ExternalImagesMode.COPY and old.mode is not ExternalImagesMode.COPY
    return copies_now or not set(new.active_sites) <= set(old.active_sites) or not set(new.sites) <= set(old.sites)


async def set_policy(
    session: AsyncSession,
    mode: ExternalImagesMode,
    sites: tuple[AllowedSite, ...],
    actor: User,
    request: Request | None = None,
) -> ExternalImagesPolicy:
    """Save the policy and write an audit entry; returns the saved policy.

    The caller commits, then gives the result to :func:`keep_policy` so this
    worker follows it at once. Instance administrators only; a change that
    :func:`widens` the policy (allowlist on, or a site added to the list in
    any mode) needs a browser session (403
    ``api_key_not_allowed`` through an API key or a login token), while
    blocking or removing sites stays open to keys, for incident automation. The setting row is locked, so two saves at
    once audit one real change each; a save that changes nothing writes nothing.
    """
    if not is_global_admin(actor):
        raise PermissionDeniedError("Only instance administrators can change the external images policy")
    new = ExternalImagesPolicy(mode, tuple(sites[:MAX_SITES]))
    await lock_settings_writes(session)
    await session.execute(
        insert(Setting).values(key=SETTING_KEY, value=BLOCKED.to_json()).on_conflict_do_nothing(index_elements=["key"])
    )
    raw = await session.scalar(select(Setting.value).where(Setting.key == SETTING_KEY).with_for_update())
    old = policy_from_setting(raw)
    if old == new:
        return new
    if widens(old, new):
        # Like turning calendar feeds on: an API key or a login token may tighten, not widen.
        require_browser_session(
            actor.id, _("Allowing images from more sites needs a signed-in browser session."), in_request=False
        )
    await session.execute(
        insert(Setting)
        .values(key=SETTING_KEY, value=new.to_json())
        .on_conflict_do_update(index_elements=["key"], set_={"value": new.to_json()})
    )
    await SecurityAuditService().log_event(
        session,
        AuditEvent.EXTERNAL_IMAGES_POLICY_CHANGED,
        user_id=actor.id,
        resource_type="setting",
        details={
            "setting": SETTING_KEY,
            "old_mode": old.mode.value,
            "new_mode": new.mode.value,
            "old_sites": [site.source for site in old.sites],
            "new_sites": [site.source for site in new.sites],
        },
        request=request,
    )
    logger.info("External images policy changed to %s with %d sites", new.mode.value, len(new.sites))
    return new
