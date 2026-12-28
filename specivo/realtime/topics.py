"""Topics a client may subscribe to, the grants they resolve to, and the audience rule.

Client topics name things by key; the hub routes by id:

=====================  ===========================  ==========================================
Client topic           Internal topic               Subscribe requires
=====================  ===========================  ==========================================
``project:<KEY>``      ``project:<project id>``     a role in the project granting ``view_issues``
``issue:<KEY-N>``      ``issue:<issue id>``         the issue is visible to the user
(implicit)             ``user:<user id>``           being the connection's user; never subscribed
=====================  ===========================  ==========================================

Subscribing resolves a :class:`Grant` (:func:`authorise`); a stale grant is
resolved again by id (:func:`reauthorise`), so a renamed project or a moved
issue keeps working. Both an unknown and a hidden target are refused with
``not_found`` at subscribe time, as the REST API answers; a grant that is lost
later is refused with ``forbidden``.

:func:`audience_allows` is the delivery rule. It is ``IssueService._visibility_clause``
applied to an event's :class:`~specivo.realtime.events.Audience`:

* the audience's project must be the grant's project;
* admin: always;
* ``all_with_private`` (a role that also grants ``view_private_issues``,
  ``issue_visibility_level.ALL_WITH_PRIVATE``): always;
* ``all`` (which covers the role setting ``default``): the issue is not
  private, or it is the user's own (``specivo.services.issue_ownership``):
  its assignee or the person an agent created it for (the audience's
  ``user_ids``), or its author (``authored_by``), an agent's authorship only
  for the person it works for now (the grant's ``is_agent`` / ``works_for_id``);
* ``own``: only those people;
* an agent bound to a person (``acting_principal.read_binding``): the
  person's grant must pass too, with the person's own visibility and the
  person's own issues (``person_id`` / ``person_visibility``), as
  ``issue_read_rule.sees_issue`` binds every read. An issue assigned to the
  agent is not the person's own;
* a private note additionally needs ``private_notes`` or authorship of the note.

The rule is evaluated for the state after the change and, when there is one,
for the state before; the event is delivered if either passes, so a user who
just lost sight of an issue still gets the signal to refetch.

:class:`DatabaseAuthoriser` is the hub's default authoriser; each call opens
its own session on the global engine.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.core.statement_timeout import current_timeout_ms, is_statement_timeout, set_local_sql
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.realtime.envelope import REASON_FORBIDDEN, REASON_NOT_FOUND
from specivo.realtime.events import TOPIC_ISSUE, TOPIC_PROJECT, Audience, issue_topic, project_topic, split_topic
from specivo.services.issue_ownership import authorship_counts

Visibility = Literal["all_with_private", "all", "own"]
TopicKind = Literal["project", "issue"]

_PROJECT_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,127}$")
_ISSUE_KEY_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]{1,127})-([1-9][0-9]{0,9})$")
_MAX_INT4 = 2**31 - 1
# Let PostgreSQL cancel a blocked statement before the hub's five-second deadline.
_GRANT_STATEMENT_TIMEOUT_MS = 4000


class TopicError(ValueError):
    """A client topic that is not well formed."""


@dataclass(frozen=True, slots=True)
class TopicRef:
    """A parsed client topic: ``kind`` and the key as the client wrote it, upper-cased."""

    kind: TopicKind
    key: str

    @property
    def name(self) -> str:
        return f"{self.kind}:{self.key}"


def parse_topic(raw: object) -> TopicRef:
    """Parse ``project:<KEY>`` or ``issue:<KEY-N>``; raises :class:`TopicError` otherwise."""
    if not isinstance(raw, str) or len(raw) > 200:
        raise TopicError("topic must be a short string")
    kind, sep, key = raw.partition(":")
    if not sep:
        raise TopicError("topic has no kind")
    if kind == TOPIC_PROJECT and _PROJECT_KEY_RE.match(key):
        return TopicRef("project", key.upper())
    if kind == TOPIC_ISSUE:
        match = _ISSUE_KEY_RE.match(key)
        if match and int(match.group(2)) <= _MAX_INT4:
            return TopicRef("issue", key.upper())
    raise TopicError(f"unknown or malformed topic {raw!r}")


@dataclass(frozen=True, slots=True)
class Grant:
    """What a subscription may receive, resolved with the permission service.

    ``topic`` is the internal topic the subscription routes on
    (``project:12`` or ``issue:345``); the other fields are the grant of the
    design: ``project_id`` (of the topic, or of the issue), ``is_admin``,
    ``visibility`` (``all_with_private``, ``all`` or ``own``), ``private_notes``
    (``JournalService.can_view_private_notes``) and ``resolved_at``.
    ``is_agent`` / ``works_for_id`` describe the user for the authorship part
    of the own-issue rule, as of the resolution. They have no defaults, so a
    grant never treats an agent's authorship as a person's by omission.
    ``visibility`` is the user's own. ``person_id`` / ``person_visibility``
    are set for an agent whose reads its person binds: the person's
    visibility, checked with the person's own issues on top. Both are None
    when nobody binds the user (a person, an autonomous agent) or the person
    is an administrator. They have no defaults either, so a grant never skips
    the person's check by omission.
    """

    topic: str
    project_id: int
    is_admin: bool
    visibility: Visibility
    private_notes: bool
    resolved_at: datetime
    is_agent: bool
    works_for_id: int | None
    person_id: int | None
    person_visibility: Visibility | None

    def is_stale(self, now: datetime, max_age_seconds: float) -> bool:
        return (now - self.resolved_at).total_seconds() > max_age_seconds

    def expired(self) -> Grant:
        """The same grant, marked for resolution before its next delivery."""
        return replace(self, resolved_at=datetime.min.replace(tzinfo=self.resolved_at.tzinfo))


@dataclass(frozen=True, slots=True)
class Refusal:
    """A subscribe that is refused, or a grant that is lost: ``not_found`` or ``forbidden``."""

    reason: str


def _passes_level(visibility: Visibility, is_private: bool, own: bool) -> bool:
    if visibility == "all_with_private":
        return True
    if visibility == "all":
        return not is_private or own
    return own


def _visible(
    grant: Grant,
    user_id: int,
    is_private: bool,
    user_ids: tuple[int, ...],
    authored_by: tuple[int, int | None] | None,
) -> bool:
    own = user_id in user_ids or (
        authored_by is not None
        and authored_by[0] == user_id
        and authorship_counts(is_agent=grant.is_agent, works_for_id=grant.works_for_id, on_behalf_of_id=authored_by[1])
    )
    if not _passes_level(grant.visibility, is_private, own):
        return False
    if grant.person_visibility is None:
        return True
    # The person's own issues: a person's authorship always counts.
    person_own = grant.person_id in user_ids or (authored_by is not None and authored_by[0] == grant.person_id)
    return _passes_level(grant.person_visibility, is_private, person_own)


def audience_allows(grant: Grant, user_id: int, audience: Audience | None) -> bool:
    """Whether the holder of *grant* (user *user_id*) may receive an event with *audience*."""
    if audience is None:
        return True
    if audience.project_id != grant.project_id:
        return False
    if grant.is_admin:
        return True
    if audience.private_note and not (grant.private_notes or audience.note_author_id == user_id):
        return False
    if _visible(grant, user_id, audience.is_private, audience.user_ids, audience.authored_by):
        return True
    if audience.was_private is None and audience.was_user_ids is None:
        return False
    was_private = audience.is_private if audience.was_private is None else audience.was_private
    if audience.was_user_ids is None:
        was_user_ids, was_authored_by = audience.user_ids, audience.authored_by
    else:
        was_user_ids, was_authored_by = audience.was_user_ids, audience.was_authored_by
    return _visible(grant, user_id, was_private, was_user_ids, was_authored_by)


# ---------------------------------------------------------------------------
# Authorisers
# ---------------------------------------------------------------------------


async def _active_user(session: AsyncSession, user_id: int) -> User | None:
    user = await session.get(User, user_id)
    if user is None or user.status != "active" or user.is_anonymous:
        return None
    return user


async def _grant_for(session: AsyncSession, user: User, project: Project, topic: str) -> Grant | None:
    """The grant of *user* on *project*, or None without ``view_issues`` or with issue tracking off.

    Admin rights by the rule for stored accounts (``acting_principal.account_holds_admin``): an
    administrator agent working for a person who is not an active administrator gets its own roles' grant.
    """
    from specivo.services import acting_principal, issue_read_rule
    from specivo.services.journal_service import JournalService

    if project.deleting_at is not None or not await issue_read_rule.module_on(session, project.id):
        return None
    is_admin = await acting_principal.account_holds_admin(session, user)
    person_id: int | None = None
    person_visibility: Visibility | None = None
    if is_admin:
        visibility: Visibility = "all"
    else:
        bound = await _bound_visibility(session, user, project)
        if bound is None:
            return None
        visibility, person_id, person_visibility = bound
    private_notes = await JournalService().can_view_private_notes(session, user, project.id)

    return Grant(
        topic=topic,
        project_id=project.id,
        is_admin=is_admin,
        visibility=visibility,
        private_notes=private_notes,
        resolved_at=utcnow(),
        is_agent=user.is_service_account,
        works_for_id=user.works_for_id,
        person_id=person_id,
        person_visibility=person_visibility,
    )


def _as_visibility(level: str) -> Visibility:
    from specivo.services import issue_visibility_level

    if level == issue_visibility_level.ALL_WITH_PRIVATE:
        return "all_with_private"
    return "own" if level == "own" else "all"


async def _bound_visibility(
    session: AsyncSession, user: User, project: Project
) -> tuple[Visibility, int | None, Visibility | None] | None:
    """*user*'s issue visibility on *project*, and for a bound agent its person's id and visibility.

    ``all_with_private`` for the level ``ALL_WITH_PRIVATE``, ``own`` for
    ``own``, ``all`` otherwise. The person part is None when *user* is not
    bound or its person is an administrator. None when *user* (or the person
    an agent works for, or a person who is not active) has no ``view_issues``
    there.
    """
    from specivo.services import acting_principal
    from specivo.services.issue_service import IssueService

    issues = IssueService()
    level = await issues._get_best_visibility(session, user, project)
    if level is None:
        return None
    binding = await acting_principal.read_binding(session, user)
    if binding is None:
        return _as_visibility(level), None, None
    person = binding.person
    if person is None:
        return None
    if person.is_admin:
        return _as_visibility(level), None, None
    person_level = await issues._get_best_visibility(session, person, project)
    if person_level is None:
        return None
    return _as_visibility(level), person.id, _as_visibility(person_level)


async def _issue_grant(session: AsyncSession, user: User, issue: Issue) -> Grant | None:
    from specivo.services.issue_service import IssueService

    if not await IssueService().is_visible(session, issue, user):
        return None
    project = await session.get(Project, issue.project_id)
    if project is None:
        return None
    return await _grant_for(session, user, project, issue_topic(issue.id))


async def _as_stored_account(session: AsyncSession, user: User) -> AbstractContextManager[object]:
    """Resolve a grant under *user*'s own principal: an agent works for its person here too.

    A socket has no API key, so no principal is current. A service account then
    acts for the person it works for now (``acting_principal.account_principal``),
    with its admin rights only while that person is an active administrator: every
    read below (the project's issue visibility, :func:`_bound_visibility`; issue reads;
    private notes) is bound to the person, as a key's would be.
    """
    from specivo.services import acting_principal

    principal = acting_principal.account_principal(user)
    if principal is None or not principal.acts_for_someone_else:
        return nullcontext()
    person = await session.get(User, principal.on_behalf_of_id)
    person_is_admin = person is not None and person.is_admin and person.status == "active"
    return acting_principal.bound(replace(principal, person_is_admin=person_is_admin))


async def authorise(session: AsyncSession, user_id: int, ref: TopicRef) -> Grant | Refusal:
    """Resolve a client topic for *user_id*; unknown and hidden targets are both ``not_found``."""
    user = await _active_user(session, user_id)
    if user is None:
        return Refusal(REASON_NOT_FOUND)
    with await _as_stored_account(session, user):
        return await _authorise(session, user, ref)


async def _authorise(session: AsyncSession, user: User, ref: TopicRef) -> Grant | Refusal:
    from specivo.services.issue_service import IssueService
    from specivo.services.project_service import ProjectService

    grant: Grant | None
    try:
        if ref.kind == TOPIC_PROJECT:
            project = await ProjectService().get_by_key(session, ref.key)
            grant = await _grant_for(session, user, project, project_topic(project.id))
        else:
            issue = await IssueService().get_by_display_key(session, ref.key, user)
            grant = await _issue_grant(session, user, issue)
    except NotFoundError:
        return Refusal(REASON_NOT_FOUND)
    return grant if grant is not None else Refusal(REASON_NOT_FOUND)


async def reauthorise(session: AsyncSession, user_id: int, grant: Grant) -> Grant | Refusal:
    """Resolve *grant* again by id; a target that is gone or hidden now is ``forbidden``."""
    parsed = split_topic(grant.topic)
    user = await _active_user(session, user_id)
    if parsed is None or user is None:
        return Refusal(REASON_FORBIDDEN)
    kind, target_id = parsed
    with await _as_stored_account(session, user):
        return await _reauthorise(session, user, grant.topic, kind, target_id)


async def _reauthorise(session: AsyncSession, user: User, topic: str, kind: str, target_id: int) -> Grant | Refusal:
    fresh: Grant | None = None
    if kind == TOPIC_PROJECT:
        project = await session.get(Project, target_id)
        if project is not None:
            fresh = await _grant_for(session, user, project, topic)
    elif kind == TOPIC_ISSUE:
        issue = await session.get(Issue, target_id)
        if issue is not None:
            fresh = await _issue_grant(session, user, issue)
    return fresh if fresh is not None else Refusal(REASON_FORBIDDEN)


class Authoriser(Protocol):
    """What the hub calls to resolve grants."""

    async def authorise(self, user_id: int, ref: TopicRef) -> Grant | Refusal: ...

    async def reauthorise(self, user_id: int, grant: Grant) -> Grant | Refusal: ...


class DatabaseAuthoriser:
    """Resolves grants in a short session of its own.

    *open_session* returns an async context manager yielding a session; by
    default a session from ``get_session_factory()`` on the global engine. The
    WebSocket route passes one that honours the ``get_db`` override, so tests
    see their own uncommitted rows.
    """

    def __init__(self, open_session: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None) -> None:
        self._open_session = open_session or _factory_session

    async def authorise(self, user_id: int, ref: TopicRef) -> Grant | Refusal:
        async with self._bounded_session() as session:
            return await authorise(session, user_id, ref)

    async def reauthorise(self, user_id: int, grant: Grant) -> Grant | Refusal:
        async with self._bounded_session() as session:
            return await reauthorise(session, user_id, grant)

    @asynccontextmanager
    async def _bounded_session(self) -> AsyncIterator[AsyncSession]:
        request_limit = current_timeout_ms() or _GRANT_STATEMENT_TIMEOUT_MS
        limit = min(_GRANT_STATEMENT_TIMEOUT_MS, request_limit)
        try:
            async with self._open_session() as session:
                await session.execute(text(set_local_sql(limit)))
                yield session
        except DBAPIError as exc:
            if is_statement_timeout(exc):
                # The session has already been closed. Let the hub handle this as a timed-out read.
                raise TimeoutError("Realtime grant statement timed out") from exc
            raise


def _factory_session() -> AbstractAsyncContextManager[AsyncSession]:
    from specivo.core.database import get_session_factory

    return get_session_factory()()
