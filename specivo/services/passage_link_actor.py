"""Who a run of the issue-key rule acts for: the person or agent whose import or edit queued it.

The rule links keys of the meeting's own project for nobody in particular.
A key of another project links only on the rights of whoever changed the
transcript (``passage_link_rules``), so the change records them with the run
it queues (:func:`capture`, a :class:`RuleActor` carried by the task) and the
run takes them up again (:func:`resolve`, a :class:`BoundActor`).

What is carried is a snapshot of the change's principal: the user, the
person an agent acted for (None for a person, and for an autonomous agent),
and the API key it came through. The run then judges with the rights they
hold **at the run**, through the same principal and the same project limit
the request had:

- the user must still be active (and no system principal);
- an agent must still work for the same person (or for nobody, if it was
  autonomous), and that person must be active;
- the key, when there was one, must still exist, belong to the user, be
  active and not expired; its project limit is read from it again (a limit
  never changes after creation).

When any of that fails :func:`resolve` answers None and the run links keys
of the own project only, as a run nobody started (an older queued job
without an actor, a system import). Nothing is audited and nothing is
logged about it: the outcome is the same as a key nobody may link.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services import acting_principal, api_key_scope

_FIELDS = ("user_id", "person_id", "api_key_id")


@dataclass(frozen=True, slots=True)
class RuleActor:
    """The principal of the change that queued a rule run, as the task carries it (JSON)."""

    user_id: int
    person_id: int | None = None
    api_key_id: int | None = None

    def to_json(self) -> dict[str, int | None]:
        return {"user_id": self.user_id, "person_id": self.person_id, "api_key_id": self.api_key_id}

    @classmethod
    def from_json(cls, value: Any) -> RuleActor | None:
        """The actor of a task argument; None for a missing or malformed one (the run then has no actor)."""
        if not isinstance(value, dict) or not all(_is_id_or_none(value.get(name)) for name in _FIELDS):
            return None
        if value.get("user_id") is None:
            return None
        return cls(int(value["user_id"]), value.get("person_id"), value.get("api_key_id"))


def _is_id_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value > 0)


def capture(actor: User | None) -> RuleActor | None:
    """The :class:`RuleActor` of a change *actor* makes now, from the current principal; None without an actor.

    Through an API key: the key and, for an agent acting for somebody else,
    that person. With no principal (a browser session): the user alone, and
    for a service account the person it works for now.
    """
    if actor is None:
        return None
    principal = acting_principal.principal_for(actor.id)
    if principal is None:
        return RuleActor(actor.id, acting_principal.account_person_id(actor))
    person = principal.on_behalf_of_id if principal.acts_for_someone_else else None
    return RuleActor(actor.id, person, principal.api_key_id)


@dataclass(frozen=True, slots=True)
class BoundActor:
    """A run's actor, taken up again: the user, and the principal and project limit to judge them under."""

    user: User
    principal: acting_principal.ActingPrincipal | None
    scope: api_key_scope.ProjectScope | None

    @contextmanager
    def bound(self) -> Iterator[User]:
        """Run a block under the actor's principal and project limit (both restored afterwards)."""
        with acting_principal.bound(self.principal), api_key_scope.bound_scope(self.scope):
            yield self.user


async def resolve(session: AsyncSession, actor: RuleActor | None) -> BoundActor | None:
    """The actor of a run, judged afresh (module docstring); None when there is none, or it no longer qualifies."""
    if actor is None:
        return None
    user = await session.get(User, actor.user_id, populate_existing=True)
    if user is None or not _active(user):
        return None
    still, person = await _person(session, user, actor.person_id)
    if not still:
        return None
    key: ApiKey | None = None
    if actor.api_key_id is not None:
        key = await session.get(ApiKey, actor.api_key_id, populate_existing=True)
        if key is None or not _key_usable(key, user):
            return None
    scope = await _scope(session, key)
    return BoundActor(user, _principal(user, person, key), scope)


def _active(user: User) -> bool:
    return user.status == "active" and not user.is_system_principal


async def _person(session: AsyncSession, user: User, person_id: int | None) -> tuple[bool, User | None]:
    """Whether *user* still acts as it did, and the person an agent acts for (None: a person, an autonomous agent)."""
    if not user.is_service_account:
        return person_id is None, None
    if user.works_for_id != person_id:
        return False, None
    if person_id is None:
        return True, None
    person = await session.get(User, person_id, populate_existing=True)
    if person is None or not _active(person):
        return False, None
    return True, person


def _key_usable(key: ApiKey, user: User) -> bool:
    return key.user_id == user.id and key.is_active and (key.expires_at is None or key.expires_at >= utcnow())


async def _scope(session: AsyncSession, key: ApiKey | None) -> api_key_scope.ProjectScope | None:
    if key is None:
        return None
    scope = await api_key_scope.resolve_project_scope(session, key.scopes)
    return None if scope is None else api_key_scope.ProjectScope(scope.project_ids, key_id=key.id)


def _principal(user: User, person: User | None, key: ApiKey | None) -> acting_principal.ActingPrincipal | None:
    """The principal the request had: a key's (``acting_principal.resolve``), an agent's own, or none (a person)."""
    if user.is_service_account:
        return acting_principal.ActingPrincipal(
            actor_id=user.id,
            api_key_id=key.id if key is not None else None,
            on_behalf_of_id=person.id if person is not None else None,
            autonomous=person is None,
            person_is_admin=person is not None and person.is_admin,
        )
    if key is not None:
        return acting_principal.ActingPrincipal(actor_id=user.id, api_key_id=key.id, on_behalf_of_id=user.id)
    return None
