"""Calendar feeds: create, list, change, rotate, revoke, and find a feed by the token in its URL.

A feed URL is a long-lived read credential, so it is handled like an API key:

- the token is 32 random bytes (``secrets.token_urlsafe``, 43 characters);
  only its SHA-256 hash is stored, with its first 8 characters
  (``token_prefix``) for lists and logs; the raw token is returned once, by
  :meth:`CalendarFeedService.create` and :meth:`~CalendarFeedService.rotate`;
- a lookup hashes the presented token and reads the row by the unique hash
  (the comparison is on the digest, so its timing says nothing about the
  token), then compares the digests again with ``hmac.compare_digest``;
- :meth:`~CalendarFeedService.resolve` answers None for an unknown token, a
  revoked feed, and an owner who may no longer use credentials (deactivated,
  or a system account; a locked account keeps its feeds, as it keeps its API
  keys: locking stops password sign-in), so the route gives them one 404;
- at most 20 active feeds per person;
- creating, rotating and revoking are audited (``calendar_feed_*``).

Creating or rotating a feed needs a browser session (:meth:`CalendarFeedService.create`):
an API key or a login token gets ``api_key_not_allowed``, through REST and the web form alike.

The instance switch :data:`ENABLED_SETTING_KEY` (on when unset): off, every
feed URL answers 404 and no feed can be created or rotated; existing feeds
can still be listed, renamed and revoked. Only :func:`set_feeds_enabled`
changes it (``PATCH /admin/settings/calendar-feeds/`` and the Administration
settings page; the generic settings PATCH refuses the key): instance
administrators only, every change audited (``calendar_feeds_switch_changed``),
and turning feeds back on, which brings every existing URL back, needs a
signed-in session.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.account_status import may_use_api_key
from specivo.core.app_url import absolute_url
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.calendar_feed import SCOPE_PROJECT, TOKEN_PREFIX_LENGTH, CalendarFeed
from specivo.models.project import Project
from specivo.models.setting import Setting
from specivo.models.user import User
from specivo.schemas.calendar_feed import CalendarFeedCreate, CalendarFeedOut, CalendarFeedPatch
from specivo.services.api_key_scope import is_global_admin
from specivo.services.browser_session import require_browser_session
from specivo.services.calendar_access import resolve_scope
from specivo.services.calendar_model import SCOPE_ME, CalendarScope
from specivo.services.ics_service import FEED_REQUESTS, FeedOptions, feed_kinds, parse_feed_kinds
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.settings_service import SettingsService, lock_settings_writes

if TYPE_CHECKING:
    from fastapi import Request

logger = logging.getLogger(__name__)

_PURGE_CACHE_GENERATION = "calendar_feed_purge_generation"
ENABLED_SETTING_KEY = "calendar_feeds_enabled"
TOKEN_BYTES = 32
MAX_ACTIVE_FEEDS = 20
#: ``last_accessed_at`` is written at most this often.
TOUCH_INTERVAL = timedelta(seconds=60)
#: What a token looks like (``token_urlsafe(32)``); anything else is unknown without a lookup.
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")

_OFF_VALUES = frozenset({"false", "0", "no", "off"})


def new_token() -> str:
    """A fresh URL token."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    """The SHA-256 hex digest stored for *token*."""
    return hashlib.sha256(token.encode()).hexdigest()


def well_formed(token: str) -> bool:
    """Whether *token* has the shape of a feed token."""
    return TOKEN_RE.fullmatch(token) is not None


def feed_path(token: str) -> str:
    """The feed's path, without the URL prefix."""
    return f"/calendar/feeds/{token}.ics"


def new_feed_kinds(scope: str) -> frozenset[str]:
    """Default kinds for a newly created feed."""
    kinds = feed_kinds()
    return kinds - {FEED_REQUESTS} if scope == SCOPE_PROJECT else kinds


def feed_url(token: str) -> str:
    """The feed's address to subscribe to: ``APP_URL`` + ``STEALTH_PREFIX`` + the path."""
    return absolute_url(feed_path(token))


def _is_on(value: str | None) -> bool:
    return value is None or value.strip().lower() not in _OFF_VALUES


async def feeds_enabled(session: AsyncSession) -> bool:
    """The instance switch: on unless the setting says ``false``."""
    return _is_on(await SettingsService().get(session, ENABLED_SETTING_KEY))


async def delivery_settings(session: AsyncSession) -> tuple[bool, str]:
    """Read the feed switch and cache generation together."""
    rows = await session.execute(
        select(Setting.key, Setting.value).where(Setting.key.in_((ENABLED_SETTING_KEY, _PURGE_CACHE_GENERATION)))
    )
    values = {key: value for key, value in rows}
    return _is_on(values.get(ENABLED_SETTING_KEY)), values.get(_PURGE_CACHE_GENERATION) or "0"


async def invalidate_on_project_purge(session: AsyncSession) -> None:
    """Reject feed bodies built before the deletion request, including in-flight cache writes."""
    from uuid import uuid4

    from specivo.services.settings_service import upsert_settings

    await upsert_settings(session, {_PURGE_CACHE_GENERATION: uuid4().hex})


async def set_feeds_enabled(session: AsyncSession, enabled: bool, actor: User, request: Request | None = None) -> bool:
    """Turn calendar feeds on or off for the instance; returns the new state.

    Instance administrators only (403 otherwise). Turning feeds on through an
    API key or a login token is 403 ``api_key_not_allowed``: it brings back every feed URL,
    revoked ones excepted, so it needs a browser session; turning them off
    stays key-accessible for incident automation. The setting row is locked,
    so two changes at once audit one real change each; a request that
    changes nothing writes nothing.
    """
    if not is_global_admin(actor):
        raise PermissionDeniedError("Only instance administrators can turn calendar feeds on or off")
    await lock_settings_writes(session)
    # Absent means on, so the row created to lock it says the same.
    await session.execute(
        insert(Setting).values(key=ENABLED_SETTING_KEY, value="true").on_conflict_do_nothing(index_elements=["key"])
    )
    old = _is_on(
        await session.scalar(select(Setting.value).where(Setting.key == ENABLED_SETTING_KEY).with_for_update())
    )
    if old == enabled:
        return enabled
    if enabled:
        require_browser_session(
            actor.id, _("Turning calendar feeds on needs a signed-in browser session."), in_request=False
        )
    await session.execute(
        update(Setting).where(Setting.key == ENABLED_SETTING_KEY).values(value="true" if enabled else "false")
    )
    active = await session.scalar(
        select(func.count()).select_from(CalendarFeed).where(CalendarFeed.revoked_at.is_(None))
    )
    await SecurityAuditService().log_event(
        session,
        AuditEvent.CALENDAR_FEEDS_SWITCH_CHANGED,
        user_id=actor.id,
        resource_type="setting",
        details={"setting": ENABLED_SETTING_KEY, "old": old, "new": enabled, "active_feeds": int(active or 0)},
        request=request,
    )
    return enabled


def feeds_disabled_error() -> AppError:
    """403 when the administrator turned calendar feeds off."""
    return AppError(
        code="calendar_feeds_disabled",
        message=_("Calendar feeds are turned off on this instance."),
        status_code=403,
    )


def feed_not_found(feed_id: int) -> NotFoundError:
    """The one answer for a feed that does not exist, is revoked or is someone else's."""
    return NotFoundError(f"Calendar feed {feed_id} not found")


def feed_out(feed: CalendarFeed, project_key: str | None) -> CalendarFeedOut:
    """*feed* as its owner lists it (REST and the My account page): never the token, only its prefix."""
    options = FeedOptions.from_stored(feed.options)
    return CalendarFeedOut(
        id=feed.id,
        name=feed.name,
        scope=feed.scope,
        project=project_key,
        kinds=sorted(options.kinds),
        issue_span=options.issue_span,
        token_prefix=feed.token_prefix,
        created_at=feed.created_at,
        last_accessed_at=feed.last_accessed_at,
    )


def owner_may_use(owner: User) -> bool:
    """Whether a feed of *owner* still answers: the API key rule (``account_status.may_use_api_key``)."""
    return may_use_api_key(owner)


class CalendarFeedService:
    """The feeds of a person (see the module docstring); every method takes the session."""

    async def list(self, session: AsyncSession, owner: User) -> list[tuple[CalendarFeed, str | None]]:
        """*owner*'s active feeds, newest first, each with its project's key (None for ``me``)."""
        rows = await session.execute(
            select(CalendarFeed, Project.key)
            .outerjoin(Project, Project.id == CalendarFeed.project_id)
            .where(CalendarFeed.user_id == owner.id, CalendarFeed.revoked_at.is_(None), Project.deleting_at.is_(None))
            .order_by(CalendarFeed.created_at.desc(), CalendarFeed.id.desc())
        )
        return [(feed, key) for feed, key in rows.tuples()]

    async def get(self, session: AsyncSession, owner: User, feed_id: int) -> tuple[CalendarFeed, str | None]:
        """*owner*'s active feed *feed_id* with its project key; 404 otherwise."""
        row = (
            await session.execute(
                select(CalendarFeed, Project.key)
                .outerjoin(Project, Project.id == CalendarFeed.project_id)
                .where(
                    CalendarFeed.id == feed_id,
                    Project.deleting_at.is_(None),
                    CalendarFeed.user_id == owner.id,
                    CalendarFeed.revoked_at.is_(None),
                )
            )
        ).first()
        if row is None:
            raise feed_not_found(feed_id)
        return row[0], row[1]

    async def create(
        self, session: AsyncSession, owner: User, data: CalendarFeedCreate, request: Request | None = None
    ) -> tuple[CalendarFeed, str | None, str]:
        """A new feed of *owner*: the row, its project key and the raw token (shown once).

        403 when feeds are off; 422 past 20 active feeds or for an unknown
        kind; for a project feed, the agenda's 404 when *owner* may not read
        the project's issues. 403 ``api_key_not_allowed`` through an API key
        or a login token (``specivo.services.browser_session``).
        """
        require_browser_session(
            owner.id, _("Creating or rotating a calendar feed needs a signed-in browser session."), in_request=False
        )
        if not await feeds_enabled(session):
            raise feeds_disabled_error()
        options = FeedOptions(
            kinds=parse_feed_kinds(data.kinds, default=new_feed_kinds(data.scope)), issue_span=data.issue_span
        )
        project = None
        if data.scope == SCOPE_PROJECT:
            resolved = await resolve_scope(session, owner, CalendarScope(SCOPE_PROJECT, (data.project or "").strip()))
            project = resolved.project
        await self._check_limit(session, owner, request)
        token = new_token()
        feed = CalendarFeed(
            user_id=owner.id,
            scope=data.scope,
            project_id=project.id if project is not None else None,
            name=data.name.strip(),
            token_hash=hash_token(token),
            token_prefix=token[:TOKEN_PREFIX_LENGTH],
            options=options.stored(),
        )
        session.add(feed)
        await session.flush()
        # ``created_at`` is a server default: read it back so the caller can serialise the row.
        await session.refresh(feed)
        await self._audit(session, AuditEvent.CALENDAR_FEED_CREATED, feed, request)
        return feed, project.key if project is not None else None, token

    async def _check_limit(self, session: AsyncSession, owner: User, request: Request | None) -> None:
        # The owner's row is locked so two creations at once cannot both pass the count, and so a
        # creation cannot interleave with a revocation of the owner's feeds (``calendar_feed_revocation``).
        from specivo.services.calendar_feed_revocation import lock_owner

        await lock_owner(session, owner.id)
        await self._check_owner_still_may(session, owner, request)
        active = await session.scalar(
            select(func.count())
            .select_from(CalendarFeed)
            .outerjoin(Project, Project.id == CalendarFeed.project_id)
            .where(CalendarFeed.user_id == owner.id, CalendarFeed.revoked_at.is_(None), Project.deleting_at.is_(None))
        )
        if int(active or 0) >= MAX_ACTIVE_FEEDS:
            raise AppError(
                code="calendar_feed_limit",
                message=_("You have %(count)d calendar feeds, the most allowed. Revoke one first.")
                % {"count": MAX_ACTIVE_FEEDS},
                status_code=422,
            )

    @staticmethod
    async def _check_owner_still_may(session: AsyncSession, owner: User, request: Request | None) -> None:
        """401 unless, read again under the owner's lock, the account may hold credentials and the request's
        session is still live: a revocation that committed while this request waited for the lock wins.
        """
        from specivo.core.security import token_revoked
        from specivo.services.request_credentials import recheck_session

        await session.refresh(owner, attribute_names=["status"])
        if not may_use_api_key(owner):
            raise token_revoked()
        if request is not None:
            await recheck_session(session, owner, request)

    async def update(
        self, session: AsyncSession, owner: User, feed_id: int, data: CalendarFeedPatch
    ) -> tuple[CalendarFeed, str | None]:
        """Rename *owner*'s feed or change what it includes; 404 when it is not theirs or revoked."""
        feed, key = await self.get(session, owner, feed_id)
        # The cache key carries the name and options, so a body built from the old ones (even by a request
        # that runs before this change commits) is never read afterwards; drop the old key's body now.
        await forget_cached(feed)
        if data.name is not None:
            feed.name = data.name.strip()
        if data.kinds is not None or data.issue_span is not None:
            current = FeedOptions.from_stored(feed.options)
            feed.options = FeedOptions(
                kinds=current.kinds
                if data.kinds is None
                else parse_feed_kinds(data.kinds, default=new_feed_kinds(feed.scope)),
                issue_span=data.issue_span or current.issue_span,
            ).stored()
        await session.flush()
        return feed, key

    async def rotate(
        self, session: AsyncSession, owner: User, feed_id: int, request: Request | None = None
    ) -> tuple[CalendarFeed, str | None, str]:
        """A new URL for *owner*'s feed; the old one answers 404 from now on. 403 when feeds are off.

        Unlike :meth:`create` it takes no owner lock and no session re-check: it changes an existing
        row, which a sweep locks too, and a swept feed keeps its ``revoked_at`` whatever its token.
        A browser session only, like :meth:`create`.
        """
        require_browser_session(
            owner.id, _("Creating or rotating a calendar feed needs a signed-in browser session."), in_request=False
        )
        if not await feeds_enabled(session):
            raise feeds_disabled_error()
        feed, key = await self.get(session, owner, feed_id)
        await forget_cached(feed)
        token = new_token()
        feed.token_hash = hash_token(token)
        feed.token_prefix = token[:TOKEN_PREFIX_LENGTH]
        await session.flush()
        await self._audit(session, AuditEvent.CALENDAR_FEED_ROTATED, feed, request)
        return feed, key, token

    async def revoke(self, session: AsyncSession, owner: User, feed_id: int, request: Request | None = None) -> None:
        """Revoke *owner*'s feed: its URL answers 404 from now on. 404 when it is not theirs or revoked."""
        feed, _key = await self.get(session, owner, feed_id)
        feed.revoked_at = utcnow()
        await session.flush()
        await forget_cached(feed)
        await self._audit(session, AuditEvent.CALENDAR_FEED_REVOKED, feed, request)

    async def resolve(self, session: AsyncSession, token: str) -> tuple[CalendarFeed, User] | None:
        """The active feed of *token* and its owner, when the owner may still use it; else None."""
        if not well_formed(token):
            return None
        digest = hash_token(token)
        row = (
            await session.execute(
                select(CalendarFeed, User)
                .join(User, User.id == CalendarFeed.user_id)
                .outerjoin(Project, Project.id == CalendarFeed.project_id)
                .where(
                    CalendarFeed.token_hash == digest, CalendarFeed.revoked_at.is_(None), Project.deleting_at.is_(None)
                )
            )
        ).first()
        if row is None:
            return None
        feed, owner = row[0], row[1]
        if not hmac.compare_digest(feed.token_hash, digest) or not owner_may_use(owner):
            return None
        return feed, owner

    @staticmethod
    async def touch(session: AsyncSession, feed: CalendarFeed, now: datetime | None = None) -> None:
        """Record that the feed was read, at most once a minute."""
        moment = now or utcnow()
        if feed.last_accessed_at is None or moment - feed.last_accessed_at >= TOUCH_INTERVAL:
            feed.last_accessed_at = moment
            await session.flush()

    @staticmethod
    def scope_of(feed: CalendarFeed, project_key: str | None) -> CalendarScope:
        """The calendar scope the feed reads: ``me``, or the project by its current key."""
        if feed.scope == SCOPE_PROJECT:
            return CalendarScope(SCOPE_PROJECT, project_key or "")
        return CalendarScope(SCOPE_ME)

    @staticmethod
    async def _audit(session: AsyncSession, event: AuditEvent, feed: CalendarFeed, request: Request | None) -> None:
        await SecurityAuditService().log_event(
            session,
            event,
            user_id=feed.user_id,
            resource_type="calendar_feed",
            resource_id=feed.id,
            project_id=feed.project_id,
            details={"scope": feed.scope, "token_prefix": feed.token_prefix},
            request=request,
        )


async def forget_cached(feed: CalendarFeed) -> None:
    """Drop the feed's cached body (after a change, a new URL or a revoke)."""
    from specivo.services.calendar_feed_delivery import drop_cache

    await drop_cache(feed)
