"""Who really acted on an audit row: the account, the agent client, the person it works for, the identity provider.

An audit row stores only ``user_id`` (no foreign key) and, for agent work,
``agent_session_id``; SCIM and SSO rows written for the identity provider have
no user at all and name the provider in ``details.provider``. This module turns
a page of rows into one :class:`AuditActor` per row with a fixed number of
queries (users, the people they work for, agent sessions, identity providers),
whatever the page size. The admin audit log page and the export feed
(``specivo.services.audit_export``) both read it, so the two always agree.

Actor types:

- ``user``: a person acted in the browser or with their own key, without an agent session.
- ``agent``: a service account, or any account acting through an agent session (MCP, or REST with a session).
  ``client`` names the agent client of the session (``claude-code``, ``codex``, ``hermes``), and
  ``works_for`` the person a service account works for.
- ``identity_provider``: a SCIM or SSO row the identity provider caused (no Specivo user acted).
  ``provider`` names it; ``subject`` is the Specivo user the change was about, when there is one.
- ``anonymous``: a request with no account behind it (a failed sign-in, a refused key).
- ``system``: a job of the instance itself (retention, maintenance), with no request.

``works_for`` is read from the account as it is now (audit rows do not record
it), and the export says so (``works_for.as_of: "now"``).

The quick filters of the admin page (people, agents, denied) are SQL clauses
built here too (:func:`quick_filter_clause`), with the same rules.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, Text, and_, false, func, literal_column, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_session import AgentSession
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.sso import SsoProvider
from specivo.models.user import User
from specivo.services.security_audit_service import AuditEvent


class ActorType(StrEnum):
    """What kind of actor a row has (see the module docstring)."""

    USER = "user"
    AGENT = "agent"
    IDENTITY_PROVIDER = "identity_provider"
    ANONYMOUS = "anonymous"
    SYSTEM = "system"


class Channel(StrEnum):
    """How the action reached Specivo."""

    WEB = "web"
    MCP = "mcp"
    API = "api"
    SCIM = "scim"
    SSO = "sso"
    SYSTEM = "system"


class QuickFilter(StrEnum):
    """The quick filters of the admin audit log."""

    PEOPLE = "people"
    AGENTS = "agents"
    DENIED = "denied"


#: Refusals and failures: what the "Denied" quick filter shows.
DENIED_EVENTS: tuple[AuditEvent, ...] = (
    AuditEvent.ACCESS_DENIED,
    AuditEvent.AUTH_FAILURE,
    AuditEvent.LOGIN_FAILURE,
    AuditEvent.SSO_LOGIN_FAILURE,
    AuditEvent.SSO_SESSION_REJECTED,
    AuditEvent.SCIM_REQUEST_REFUSED,
    AuditEvent.ON_BEHALF_OF_REFUSED,
    AuditEvent.RECURRING_AUTHOR_REFUSED,
    AuditEvent.MEETING_TRANSCRIPT_IMPORT_REFUSED,
    AuditEvent.HERMES_EVENT_REJECTED,
    AuditEvent.SPEECH_WEBHOOK_REJECTED,
    AuditEvent.MAIL_IN_SOURCE_REJECTED,
)

#: The event types the identity provider itself causes (its SCIM calls, its back-channel messages, the
#: sessions and group claims it sends). A user-less ``sso_login_failure`` or ``sso_logout`` comes from a
#: browser, and a provider's configuration change from an administrator or the command line: not these.
_PROVIDER_EVENTS = frozenset(
    event.value
    for event in (
        AuditEvent.SSO_BACKCHANNEL_LOGOUT,
        AuditEvent.SSO_SESSION_REJECTED,
        AuditEvent.SSO_GROUPS_OVERAGE,
        AuditEvent.SCIM_USER_CREATED,
        AuditEvent.SCIM_USER_UPDATED,
        AuditEvent.SCIM_USER_DEPROVISIONED,
        AuditEvent.SCIM_GROUP_CREATED,
        AuditEvent.SCIM_GROUP_UPDATED,
        AuditEvent.SCIM_GROUP_DELETED,
        AuditEvent.SCIM_REQUEST_REFUSED,
    )
)
_API_EVENTS = frozenset({AuditEvent.API_REQUEST.value, AuditEvent.API_KEY_USED.value})


@dataclass(frozen=True, slots=True)
class Person:
    """A Specivo account named on a row: its id and login (None once the account is deleted)."""

    id: int
    login: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "login": self.login}


@dataclass(frozen=True, slots=True)
class Provider:
    """An identity provider: the slug the row names and its display name (None once it is deleted)."""

    slug: str
    name: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"slug": self.slug, "name": self.name}


@dataclass(frozen=True, slots=True)
class AuditActor:
    """Who acted on one audit row, and through which channel."""

    type: ActorType
    channel: Channel
    account: Person | None = None
    is_service_account: bool = False
    client: str | None = None
    works_for: Person | None = None
    provider: Provider | None = None
    subject: Person | None = None

    def as_dict(self) -> dict[str, Any]:
        """The actor as the export feed carries it (schema version 1 of the envelope)."""
        return {
            "type": self.type.value,
            "channel": self.channel.value,
            "id": self.account.id if self.account else None,
            "login": self.account.login if self.account else None,
            "service_account": self.is_service_account,
            "client": self.client,
            "works_for": {**self.works_for.as_dict(), "as_of": "now"} if self.works_for else None,
            "provider": self.provider.as_dict() if self.provider else None,
            "subject": self.subject.as_dict() if self.subject else None,
        }


@dataclass(frozen=True, slots=True)
class _Account:
    login: str
    is_service_account: bool
    works_for_id: int | None


@dataclass(slots=True)
class _Lookups:
    """What one page of rows names, each loaded with one query."""

    accounts: dict[int, _Account]
    clients: dict[int, str | None]
    providers: dict[str, str]


def _details(log: SecurityAuditLog) -> dict[str, Any]:
    return log.details if isinstance(log.details, dict) else {}


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _provider_slug(log: SecurityAuditLog) -> str | None:
    """The identity provider a user-less row it caused names (``details.provider``), else None."""
    if log.user_id is not None or log.event_type not in _PROVIDER_EVENTS:
        return None
    slug = _details(log).get("provider")
    return slug if isinstance(slug, str) and slug else None


def _subject_id(log: SecurityAuditLog) -> int | None:
    """The Specivo user an identity provider's row is about (``details.user_id``)."""
    return _int_or_none(_details(log).get("user_id"))


def _channel(log: SecurityAuditLog) -> Channel:
    source = _details(log).get("source")
    if source == "mcp":
        return Channel.MCP
    if source == "scim":
        return Channel.SCIM
    if source == "rest" or log.event_type in _API_EVENTS:
        return Channel.API
    if _provider_slug(log) is not None:
        return Channel.SSO
    if log.request_id is None and log.ip_address is None:
        return Channel.SYSTEM
    return Channel.WEB


async def _load(session: AsyncSession, logs: Sequence[SecurityAuditLog]) -> _Lookups:
    user_ids = {log.user_id for log in logs if log.user_id is not None}
    user_ids |= {sid for log in logs if _provider_slug(log) is not None and (sid := _subject_id(log)) is not None}
    accounts: dict[int, _Account] = {}
    if user_ids:
        rows = await session.execute(
            select(User.id, User.login, User.is_service_account, User.works_for_id).where(User.id.in_(user_ids))
        )
        accounts = {r.id: _Account(r.login, bool(r.is_service_account), r.works_for_id) for r in rows}
    bosses = {a.works_for_id for a in accounts.values() if a.works_for_id is not None} - accounts.keys()
    if bosses:
        rows = await session.execute(select(User.id, User.login).where(User.id.in_(bosses)))
        accounts |= {r.id: _Account(r.login, False, None) for r in rows}
    session_ids = {log.agent_session_id for log in logs if log.agent_session_id is not None}
    clients: dict[int, str | None] = {}
    if session_ids:
        rows = await session.execute(
            select(AgentSession.id, AgentSession.client_name).where(AgentSession.id.in_(session_ids))
        )
        clients = {r.id: r.client_name for r in rows}
    slugs = {slug for log in logs if (slug := _provider_slug(log)) is not None}
    providers: dict[str, str] = {}
    if slugs:
        rows = await session.execute(
            select(SsoProvider.slug, SsoProvider.display_name).where(SsoProvider.slug.in_(slugs))
        )
        providers = {r.slug: r.display_name for r in rows}
    return _Lookups(accounts, clients, providers)


def _person(lookups: _Lookups, user_id: int) -> Person:
    account = lookups.accounts.get(user_id)
    return Person(user_id, account.login if account else None)


def _actor(log: SecurityAuditLog, lookups: _Lookups) -> AuditActor:
    channel = _channel(log)
    slug = _provider_slug(log)
    if slug is not None:
        subject_id = _subject_id(log)
        return AuditActor(
            type=ActorType.IDENTITY_PROVIDER,
            channel=channel,
            provider=Provider(slug, lookups.providers.get(slug)),
            subject=_person(lookups, subject_id) if subject_id is not None else None,
        )
    if log.user_id is None:
        kind = ActorType.SYSTEM if channel is Channel.SYSTEM else ActorType.ANONYMOUS
        return AuditActor(type=kind, channel=channel)
    account = lookups.accounts.get(log.user_id)
    is_service = bool(account and account.is_service_account)
    in_session = log.agent_session_id is not None or channel is Channel.MCP
    boss = account.works_for_id if account and is_service else None
    return AuditActor(
        type=ActorType.AGENT if is_service or in_session else ActorType.USER,
        channel=channel,
        account=_person(lookups, log.user_id),
        is_service_account=is_service,
        client=lookups.clients.get(log.agent_session_id) if log.agent_session_id is not None else None,
        works_for=_person(lookups, boss) if boss is not None else None,
    )


async def resolve_actors(session: AsyncSession, logs: Sequence[SecurityAuditLog]) -> list[AuditActor]:
    """The actor of each row of *logs*, in order; at most four queries in all."""
    if not logs:
        return []
    lookups = await _load(session, logs)
    return [_actor(log, lookups) for log in logs]


def _service_account_ids() -> Any:
    return select(User.id).where(User.is_service_account.is_(True)).scalar_subquery()


def _from_mcp() -> ColumnElement[bool]:
    # ``details ->> 'source'`` with the key written into the SQL (see ``security_audit_service._details_text``).
    # Coalesced, so a row without ``source`` is false rather than NULL under NOT (the People filter).
    source = SecurityAuditLog.details.op("->>", return_type=Text)(literal_column("'source'"))
    return func.coalesce(source, "") == "mcp"


def quick_filter_clause(name: QuickFilter) -> ColumnElement[bool]:
    """The rows a quick filter keeps.

    - People: rows of a person's account acting without an agent session, MCP or not a service account.
    - Agents: rows of a service account, or of any account acting in an agent session or through MCP.
    - Denied: the refusals and failures in :data:`DENIED_EVENTS`.
    """
    if name is QuickFilter.DENIED:
        return SecurityAuditLog.event_type.in_([event.value for event in DENIED_EVENTS])
    agent = or_(
        SecurityAuditLog.agent_session_id.is_not(None),
        _from_mcp(),
        SecurityAuditLog.user_id.in_(_service_account_ids()),
    )
    if name is QuickFilter.AGENTS:
        return agent
    if name is QuickFilter.PEOPLE:
        return and_(SecurityAuditLog.user_id.is_not(None), not_(agent.self_group()))
    return false()


def parse_quick_filter(value: str) -> QuickFilter | None:
    """The quick filter named *value*, or None (empty or unknown)."""
    return QuickFilter(value) if value in QuickFilter.__members__.values() else None
