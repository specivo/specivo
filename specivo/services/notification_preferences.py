"""Notification preferences: what reaches a user's inbox and mailbox.

The one implementation of the preferences, shared by the notification writer,
the REST API, the settings card and the header bell.

Two kinds of settings:

* **Channels per category** (``notification_preferences`` rows): ``in_app``
  and ``email`` for each of ``direct``, ``comments``, ``changes`` and
  ``system``, globally (``project_id`` null) or for one project. Lookup
  order: the project row, the global row, the built-in default
  (:data:`DEFAULT_CHANNELS`). A global choice equal to the default is not
  stored, so a user who never changed anything has no rows and follows the
  defaults if they change. A project override is stored as given, even when
  it matches the global choice: what the project's grid shows is what applies
  there.
* **User-level settings** under ``users.preferences["notifications"]``:
  ``agent_activity`` (``all``, ``important``, ``none``),
  ``email_delay_minutes`` (0 to 60) and ``live_announcements``. Readers fall
  back to the default on a missing or unreadable value; a value equal to the
  default is not stored.

``direct.in_app`` cannot be switched off through the API (the schema refuses
it with 422), so a mention or an assignment always reaches the inbox. The
writer honours whatever row exists.

A project-limited API key reads the document with ``projects`` narrowed to its
projects and may change only those projects' overrides: the global part and
the user-level settings are account-wide (403).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any

from sqlalchemy import ARRAY, Text, bindparam, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.models.notification import CATEGORIES, NotificationCategory, NotificationPreference
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.user import User
from specivo.schemas.notification import (
    MAX_EMAIL_DELAY_MINUTES,
    Category,
    ChannelsDoc,
    NotificationPreferencesIn,
    NotificationPreferencesOut,
)
from specivo.services.api_key_scope import project_in_scope, require_unlimited_key

#: ``(in_app, email)``.
Channels = tuple[bool, bool]

#: Built-in ``(in_app, email)`` per category, used when the user has no preference row.
DEFAULT_CHANNELS: dict[str, Channels] = {
    NotificationCategory.DIRECT: (True, True),
    NotificationCategory.COMMENTS: (True, True),
    # Owner decision: no mail for status and field changes unless the user turns it on.
    NotificationCategory.CHANGES: (True, False),
    NotificationCategory.SYSTEM: (True, True),
}

#: The key under ``users.preferences`` that holds the user-level settings.
SETTINGS_KEY = "notifications"
AGENT_ACTIVITY_VALUES = ("all", "important", "none")
DEFAULT_AGENT_ACTIVITY = "all"
DEFAULT_EMAIL_DELAY_MINUTES = 10
DEFAULT_LIVE_ANNOUNCEMENTS = True

_UNIQUE = "uq_notification_preferences_user_project_category"


# ---------------------------------------------------------------------------
# User-level settings
# ---------------------------------------------------------------------------


def user_settings(user: User) -> Mapping[str, Any]:
    """The raw ``users.preferences["notifications"]`` document (empty when missing or unreadable)."""
    prefs = user.preferences if isinstance(user.preferences, dict) else {}
    settings = prefs.get(SETTINGS_KEY)
    return settings if isinstance(settings, dict) else {}


def agent_activity(user: User) -> str:
    """The user's ``agent_activity`` setting: ``all`` (default), ``important`` or ``none``."""
    value = user_settings(user).get("agent_activity")
    return value if value in AGENT_ACTIVITY_VALUES else DEFAULT_AGENT_ACTIVITY


def email_delay_minutes(user: User) -> int:
    """The user's ``email_delay_minutes``, clamped to 0..60; 10 when missing or unreadable."""
    raw = user_settings(user).get("email_delay_minutes", DEFAULT_EMAIL_DELAY_MINUTES)
    if isinstance(raw, bool):
        return DEFAULT_EMAIL_DELAY_MINUTES
    try:
        minutes = int(raw)
    except TypeError, ValueError:
        return DEFAULT_EMAIL_DELAY_MINUTES
    return min(max(minutes, 0), MAX_EMAIL_DELAY_MINUTES)


def email_delay(user: User) -> timedelta:
    """:func:`email_delay_minutes` as a ``timedelta``."""
    return timedelta(minutes=email_delay_minutes(user))


def live_announcements(user: User) -> bool:
    """The user's ``live_announcements`` setting: screen reader announcements of live changes, default on."""
    value = user_settings(user).get("live_announcements", DEFAULT_LIVE_ANNOUNCEMENTS)
    return value if isinstance(value, bool) else DEFAULT_LIVE_ANNOUNCEMENTS


_USER_DEFAULTS: dict[str, Any] = {
    "agent_activity": DEFAULT_AGENT_ACTIVITY,
    "email_delay_minutes": DEFAULT_EMAIL_DELAY_MINUTES,
    "live_announcements": DEFAULT_LIVE_ANNOUNCEMENTS,
}


# Sets the user's notification settings from the row's current value (never from the
# object loaded at request start): the stored object (or {} when it is missing or not an
# object) with ``:set`` merged in and the keys in ``:drop`` removed; an empty result
# removes the ``notifications`` key. The merge expression appears twice on purpose.
_UPDATE_USER_SETTINGS = text(
    "UPDATE users SET preferences = CASE"
    " WHEN ((CASE WHEN jsonb_typeof(preferences -> 'notifications') = 'object'"
    " THEN preferences -> 'notifications' ELSE '{}'::jsonb END)"
    " || CAST(:set AS jsonb)) - CAST(:drop AS text[]) = '{}'::jsonb"
    " THEN preferences - 'notifications'"
    " ELSE jsonb_set(preferences, '{notifications}',"
    " ((CASE WHEN jsonb_typeof(preferences -> 'notifications') = 'object'"
    " THEN preferences -> 'notifications' ELSE '{}'::jsonb END)"
    " || CAST(:set AS jsonb)) - CAST(:drop AS text[]))"
    " END WHERE id = :user_id"
).bindparams(bindparam("drop", type_=ARRAY(Text)))


async def _store_user_settings(session: AsyncSession, user: User, changes: Mapping[str, Any]) -> None:
    """Write the given user-level settings; a value equal to its default is removed instead.

    One atomic UPDATE that merges into the stored ``preferences`` document, so
    a concurrent change of another key (an avatar colour, another setting)
    is never overwritten. The in-memory user is refreshed afterwards.
    """
    if not changes:
        return
    to_set = {key: value for key, value in changes.items() if value != _USER_DEFAULTS[key]}
    to_drop = sorted(key for key in changes if key not in to_set)
    await session.execute(_UPDATE_USER_SETTINGS, {"set": json.dumps(to_set), "drop": to_drop, "user_id": user.id})
    await session.refresh(user, ["preferences"])


# ---------------------------------------------------------------------------
# Channels, for the writer
# ---------------------------------------------------------------------------


async def resolve_channels(
    session: AsyncSession, project_id: int, wanted: Collection[tuple[int, str]]
) -> dict[tuple[int, str], Channels]:
    """``(in_app, email)`` per ``(user_id, category)`` in *project_id*: the project row, the global row, the default.

    One query for every user and category of an event.
    """
    if not wanted:
        return {}
    user_ids = {uid for uid, _category in wanted}
    categories = {category for _uid, category in wanted}
    rows = await session.execute(
        select(
            NotificationPreference.user_id,
            NotificationPreference.project_id,
            NotificationPreference.category,
            NotificationPreference.in_app,
            NotificationPreference.email,
        ).where(
            NotificationPreference.user_id.in_(user_ids),
            NotificationPreference.category.in_(categories),
            or_(NotificationPreference.project_id == project_id, NotificationPreference.project_id.is_(None)),
        )
    )
    project_rows: dict[tuple[int, str], Channels] = {}
    global_rows: dict[tuple[int, str], Channels] = {}
    for user_id, pref_project_id, category, in_app, email in rows:
        target = global_rows if pref_project_id is None else project_rows
        target[(user_id, category)] = (bool(in_app), bool(email))
    return {key: project_rows.get(key) or global_rows.get(key) or DEFAULT_CHANNELS[key[1]] for key in wanted}


# ---------------------------------------------------------------------------
# The document, for the API and the settings card
# ---------------------------------------------------------------------------


def _doc(channels: Channels) -> ChannelsDoc:
    return ChannelsDoc(in_app=channels[0], email=channels[1])


async def read_preferences(session: AsyncSession, user: User) -> NotificationPreferencesOut:
    """The effective document of *user*.

    ``projects`` lists only projects the caller may still reach (narrowed to a
    project-limited API key's projects), by key, in key order, each with the
    categories it overrides.
    """
    from specivo.services.project_service import ProjectService

    global_rows = await session.execute(
        select(NotificationPreference.category, NotificationPreference.in_app, NotificationPreference.email).where(
            NotificationPreference.user_id == user.id, NotificationPreference.project_id.is_(None)
        )
    )
    stored = {category: (bool(in_app), bool(email)) for category, in_app, email in global_rows}
    categories = {c: _doc(stored.get(c) or DEFAULT_CHANNELS[c]) for c in CATEGORIES}

    stmt = (
        select(
            Project.key, NotificationPreference.category, NotificationPreference.in_app, NotificationPreference.email
        )
        .join(Project, Project.id == NotificationPreference.project_id)
        .where(NotificationPreference.user_id == user.id)
        .order_by(Project.key, NotificationPreference.category)
    )
    accessible = await ProjectService().accessible_projects_clause(session, user)
    if accessible is not None:
        stmt = stmt.where(accessible)
    projects: dict[str, dict[str, ChannelsDoc]] = {}
    for key, category, in_app, email in await session.execute(stmt):
        projects.setdefault(key, {})[category] = _doc((bool(in_app), bool(email)))

    return NotificationPreferencesOut(
        categories=categories,
        projects=projects,
        agent_activity=agent_activity(user),
        email_delay_minutes=email_delay_minutes(user),
        live_announcements=live_announcements(user),
    )


async def update_preferences(
    session: AsyncSession, user: User, data: NotificationPreferencesIn
) -> NotificationPreferencesOut:
    """Apply a ``PUT`` body and answer the new effective document.

    A project with overrides that the caller cannot reach is a
    ``NotFoundError`` (404), and two entries naming one project a
    ``ValidationError`` (422), both checked before anything is written (see
    :func:`_resolve_projects`). A project-limited API key that touches the
    global part or the user-level settings is refused (403).
    """
    if data.touches_global():
        require_unlimited_key()

    project_changes = await _resolve_projects(session, user, data.projects or {})

    # Lock the user's rows in one order first, so two PUTs of the same user wait
    # for each other instead of deadlocking; every write below follows the same
    # order (global first, then projects by id, categories sorted).
    await session.execute(
        select(NotificationPreference.id)
        .where(NotificationPreference.user_id == user.id)
        .order_by(NotificationPreference.project_id.asc().nulls_first(), NotificationPreference.category)
        .with_for_update()
    )
    if data.categories:
        await _write_global(session, user.id, data.categories)
    for project_id, overrides in sorted(project_changes.items()):
        await _replace_project(session, user.id, project_id, overrides or {})

    await _store_user_settings(
        session,
        user,
        {
            key: value
            for key, value in (
                ("agent_activity", data.agent_activity),
                ("email_delay_minutes", data.email_delay_minutes),
                ("live_announcements", data.live_announcements),
            )
            if value is not None
        },
    )
    await session.flush()
    return await read_preferences(session, user)


async def _resolve_projects(
    session: AsyncSession, user: User, entries: Mapping[str, Mapping[Category, ChannelsDoc] | None]
) -> dict[int, Mapping[Category, ChannelsDoc] | None]:
    """Project id per entry of a ``PUT``, all resolved before anything is written.

    An entry with overrides needs a project the caller may reach (404
    otherwise). A ``null`` entry only removes the caller's own rows, so it is
    resolved **only** against projects the caller already has preference rows
    for (by current key or retired key) or may read; a key that matches none
    of those is skipped silently, whether or not such a project exists, so
    the answer never tells a hidden project from a missing one. A project outside a
    limited API key is skipped too. Two entries naming one project (case
    variants, an old key and the current one) are a 422; only projects the
    caller can read or already has rows for are ever resolved, so the 422
    reveals nothing new.
    """
    from specivo.services.project_service import ProjectService

    projects = ProjectService()
    resolved: dict[int, Mapping[Category, ChannelsDoc] | None] = {}
    named_by: dict[int, str] = {}
    for key, categories in entries.items():
        if categories is None:
            project_id = await _own_project_id(session, user.id, key.upper())
            if project_id is None:
                # Not one of the caller's own: a project the caller can read still
                # counts for the duplicate check; anything else is skipped.
                try:
                    project_id = (await projects.get_readable_by_key(session, key.upper(), user)).id
                except NotFoundError:
                    continue
            if not project_in_scope(project_id):
                continue
        else:
            try:
                project_id = (await projects.get_readable_by_key(session, key.upper(), user)).id
            except NotFoundError:
                raise NotFoundError(f"Project '{key}' not found", field="projects") from None
        if project_id in named_by:
            raise ValidationError(
                f"Projects '{named_by[project_id]}' and '{key}' name the same project", field="projects"
            )
        named_by[project_id] = key
        resolved[project_id] = categories
    return resolved


async def _own_project_id(session: AsyncSession, user_id: int, key: str) -> int | None:
    """The project named *key* (current or retired key) among those *user_id* has preference rows for."""
    stmt = (
        select(NotificationPreference.project_id)
        .join(Project, Project.id == NotificationPreference.project_id)
        .outerjoin(ProjectKeyAlias, ProjectKeyAlias.project_id == Project.id)
        .where(
            NotificationPreference.user_id == user_id,
            or_(Project.key == key, ProjectKeyAlias.old_key == key),
        )
        .limit(1)
    )
    return await session.scalar(stmt)


async def _write_global(session: AsyncSession, user_id: int, categories: Mapping[Category, ChannelsDoc]) -> None:
    """Store each category's global choice; a choice equal to the default removes the row."""
    to_store = {c: ch for c, ch in categories.items() if (ch.in_app, ch.email) != DEFAULT_CHANNELS[c]}
    to_default = sorted(c for c in categories if c not in to_store)
    if to_default:
        await session.execute(
            delete(NotificationPreference).where(
                NotificationPreference.user_id == user_id,
                NotificationPreference.project_id.is_(None),
                NotificationPreference.category.in_(to_default),
            )
        )
    await _upsert(session, user_id, None, to_store)


async def _replace_project(
    session: AsyncSession, user_id: int, project_id: int, categories: Mapping[Category, ChannelsDoc]
) -> None:
    """Make the project's overrides exactly *categories* (none removes them all)."""
    stmt = delete(NotificationPreference).where(
        NotificationPreference.user_id == user_id, NotificationPreference.project_id == project_id
    )
    if categories:
        stmt = stmt.where(NotificationPreference.category.not_in(sorted(categories)))
    await session.execute(stmt)
    await _upsert(session, user_id, project_id, categories)


async def _upsert(
    session: AsyncSession, user_id: int, project_id: int | None, categories: Mapping[Category, ChannelsDoc]
) -> None:
    if not categories:
        return
    stmt = pg_insert(NotificationPreference).values(
        [
            {"user_id": user_id, "project_id": project_id, "category": c, "in_app": ch.in_app, "email": ch.email}
            for c, ch in sorted(categories.items())
        ]
    )
    await session.execute(
        stmt.on_conflict_do_update(
            constraint=_UNIQUE,
            set_={"in_app": stmt.excluded.in_app, "email": stmt.excluded.email, "updated_at": func.now()},
        )
    )


__all__ = [
    "AGENT_ACTIVITY_VALUES",
    "DEFAULT_AGENT_ACTIVITY",
    "DEFAULT_CHANNELS",
    "DEFAULT_EMAIL_DELAY_MINUTES",
    "DEFAULT_LIVE_ANNOUNCEMENTS",
    "MAX_EMAIL_DELAY_MINUTES",
    "Channels",
    "agent_activity",
    "email_delay",
    "email_delay_minutes",
    "live_announcements",
    "read_preferences",
    "resolve_channels",
    "update_preferences",
    "user_settings",
]
