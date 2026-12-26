"""What conversations need from core, as four ports: the only way this package asks core anything.

The package never imports a core model (other than the shared base) or a
core service; it asks through these protocols, which core implements in
``specivo.services.conversation_ports`` and registers at start-up
(:func:`register`). Tests register fakes the same way (:func:`override`).
When conversations move to their own database, these are the calls that
become remote; nothing else crosses.

:class:`ProjectAccess`
    Who is acting and what they may reach: the call's acting principal (API
    key, agent session, the person acted for, autonomous), whether a person
    is signed in, the viewers a write must satisfy (the actor and the person
    an agent acts for), the projects a user may open conversations of a kind
    in (module on, within an API key's project limit, narrowed to the acted-
    for person), the module state, and one permission in one project.
:class:`People`
    Users and external participants as a reader may see them: display names
    ("Someone" for a user the reader may not list), active state, which ids
    still exist (users, API keys, agent sessions, external participants),
    the candidates speaker matching may name, and the external participant
    directory (find, create, names).
:class:`Targets`
    Whether an issue or a wiki page is visible to, and editable by, an actor.
:class:`ProjectFacts`
    Key, time zone, search language and working hours of projects; a project
    missing from the answer is gone.

The actor type is core's ``User``, imported for type checking only: an actor
is an object handed in by the caller, never loaded or queried here.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

if TYPE_CHECKING:
    from specivo.conversations.schemas.people import ExternalParticipantOut, ParticipantUserOut
    from specivo.models.user import User

#: ``("user", id)`` or ``("external", id)``.
PersonKey = tuple[str, int]
#: ``("issue", id)`` or ``("wiki_page", id)``.
TargetItem = tuple[str, int]
#: A clause over a person id column: true where that person is on the owner's roster.
RosterClause = Callable[[Any], ColumnElement[bool]]

#: The core module that implements the ports and registers them (and the policies of the kinds).
CORE_ADAPTERS = "specivo.services.conversation_ports"


@dataclass(frozen=True, slots=True)
class Principal:
    """The acting principal of a call: the API key and agent session it came through, the person acted for."""

    api_key_id: int | None = None
    agent_session_id: int | None = None
    on_behalf_of_id: int | None = None
    autonomous: bool = False


@dataclass(frozen=True, slots=True)
class Candidate:
    """Someone a speaker label may name: a user (display name, login) or an external participant (name)."""

    key: PersonKey
    name: str | None
    login: str | None
    participant: bool


@dataclass(frozen=True, slots=True)
class ProjectFact:
    """What conversations read of a project; ``None`` where the project sets nothing (the instance default)."""

    id: int
    key: str
    time_zone: str | None
    search_language: str | None
    working_hours: dict[str, Any] | None


class ProjectAccess(Protocol):
    """See the module docstring."""

    def principal(self, actor: User) -> Principal | None:
        """The acting principal of *actor*'s call; None for a plain signed-in person or a task."""
        ...

    def in_browser(self, actor: User) -> bool:
        """Whether *actor* is a person signed in with a browser session (not a login token, a key or a task)."""
        ...

    def is_instance_admin(self, actor: User) -> bool:
        """Whether *actor* holds instance-wide administrator rights in this call.

        Not through a project-limited key, and not an administrator's agent
        acting for a person who is no administrator.
        """
        ...

    async def viewers(self, session: AsyncSession, actor: User) -> list[User]:
        """*actor*, and the person an agent acts for: both must be able to see what a write names."""
        ...

    async def granted_project_ids(self, session: AsyncSession, actor: User, kind: str) -> set[int]:
        """The projects in which *actor* may open conversations of *kind*; see the module docstring.

        Per project only: a reader still applies the conversation's own access
        (``members`` conversations open to their members; an administrator
        opens every conversation of a granted project, as every meeting).
        """
        ...

    async def module_enabled(self, session: AsyncSession, project_id: int, kind: str) -> bool:
        """Whether the module of conversations of *kind* is on in the project."""
        ...

    async def has_permission(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> bool:
        """Whether *actor* holds *permission* in the project (the actor alone; no person is consulted)."""
        ...


class People(Protocol):
    """See the module docstring."""

    async def people_out(
        self, session: AsyncSession, reader: User, user_ids: set[int]
    ) -> dict[int, ParticipantUserOut]:
        """How *reader* sees each user: named when they may list them, else "Someone" without an id."""
        ...

    async def actors_out(
        self, session: AsyncSession, reader: User, project_id: int, user_ids: set[int]
    ) -> dict[int, ParticipantUserOut]:
        """Who did something in the project: as :meth:`people_out` for a reader inside the project
        (a member or an administrator, and an agent's person too), else a role without an id."""
        ...

    async def lock_users(self, session: AsyncSession, user_ids: Iterable[int]) -> set[int]:
        """Those of *user_ids* that exist, their rows locked ``FOR KEY SHARE`` until the transaction ends.

        A writer that stores a user id in ``conv`` takes it first: a concurrent
        delete of the user then waits for the writer, and its own clean-up
        sees the row the writer stored (or the writer sees the user gone).
        """
        ...

    async def existing_ids(self, session: AsyncSession, kind: str, ids: Iterable[int]) -> set[int]:
        """Those of *ids* that still exist; *kind* is ``user``, ``api_key``, ``agent_session`` or
        ``external_participant`` (the soft references conversations keep; deleted rows are absent)."""
        ...

    async def listable_user_ids(self, session: AsyncSession, viewers: Sequence[User], user_ids: set[int]) -> set[int]:
        """Of *user_ids*: active, real people (no service account) every one of *viewers* may list."""
        ...

    async def find_user(
        self, session: AsyncSession, viewers: Sequence[User], *, user_id: int | None, login: str | None
    ) -> int | None:
        """The id of the user named by id or login (any case) if :meth:`listable_user_ids` would keep it.

        One statement whether the user does not exist or may not be named.
        """
        ...

    async def user_candidates(
        self,
        session: AsyncSession,
        project_id: int,
        viewers: Sequence[User],
        names: set[str],
        on_roster: RosterClause,
    ) -> list[Candidate]:
        """Users on the roster or members of the project whose display name or login may be one of *names*.

        Only active, real people (not service accounts) every one of *viewers*
        may list; ``participant`` is *on_roster*.
        """
        ...

    async def lock_external_changes(self, session: AsyncSession, project_id: int) -> None:
        """Serialise the writes that lock the project's external participants, until the transaction ends."""
        ...

    async def external_candidates(
        self,
        session: AsyncSession,
        project_id: int,
        viewers: Sequence[User],
        on_roster: RosterClause,
        *,
        ids: set[int] | None = None,
        names: set[str] | None = None,
    ) -> list[Candidate]:
        """The project's external participants every one of *viewers* sees, by id or by lower-cased name.

        Key-share-locked (``FOR KEY SHARE``) against a prune, after :meth:`lock_external_changes`.
        """
        ...

    async def externals_by_ids(
        self, session: AsyncSession, project_id: int, ids: Sequence[int], actor: User
    ) -> set[int]:
        """Of *ids*, the project's external participants *actor* sees."""
        ...

    async def find_or_create_external(
        self, session: AsyncSession, project_id: int, name: str, actor: User, viewers: Sequence[User]
    ) -> int:
        """The id of the project's external participant of that name the viewers see, created when there is none."""
        ...

    async def externals_out(self, session: AsyncSession, ids: Iterable[int]) -> dict[int, ExternalParticipantOut]:
        """The external participants of *ids* (the caller checked the reader may open what names them)."""
        ...


class Targets(Protocol):
    """See the module docstring."""

    async def visible(self, session: AsyncSession, actor: User, items: Sequence[TargetItem]) -> set[TargetItem]:
        """Of *items*, those *actor* may see (a missing one is not visible)."""
        ...

    async def editable(self, session: AsyncSession, actor: User, items: Sequence[TargetItem]) -> set[TargetItem]:
        """Of *items*, those *actor* may see and change (``edit_issues``, ``manage_wiki``), and its person too."""
        ...


class ProjectFacts(Protocol):
    """See the module docstring."""

    async def facts(self, session: AsyncSession, project_ids: Iterable[int]) -> dict[int, ProjectFact]:
        """The facts of the projects of *project_ids* that exist."""
        ...


@dataclass(slots=True)
class _Registry:
    access: ProjectAccess | None = None
    people: People | None = None
    targets: Targets | None = None
    facts: ProjectFacts | None = None


_registry = _Registry()
#: Whether core's adapters registered themselves (:func:`mark_core_loaded`).
_core_loaded = False


def mark_core_loaded() -> None:
    """Core's adapters call this once they registered the ports, the policies and the hooks."""
    global _core_loaded
    _core_loaded = True


def register(
    *,
    access: ProjectAccess | None = None,
    people: People | None = None,
    targets: Targets | None = None,
    facts: ProjectFacts | None = None,
) -> None:
    """Install the implementations given (the others stay)."""
    if access is not None:
        _registry.access = access
    if people is not None:
        _registry.people = people
    if targets is not None:
        _registry.targets = targets
    if facts is not None:
        _registry.facts = facts


@contextmanager
def override(
    *,
    access: ProjectAccess | None = None,
    people: People | None = None,
    targets: Targets | None = None,
    facts: ProjectFacts | None = None,
) -> Iterator[None]:
    """Use the given implementations inside the block (tests), then restore the previous ones."""
    ensure_core()
    saved = _Registry(_registry.access, _registry.people, _registry.targets, _registry.facts)
    register(access=access, people=people, targets=targets, facts=facts)
    try:
        yield
    finally:
        _registry.access, _registry.people = saved.access, saved.people
        _registry.targets, _registry.facts = saved.targets, saved.facts


def ensure_core() -> None:
    """Load core's implementations once when nothing registered them yet (a worker, a script, a test).

    The web app registers them at start-up; this keeps any other entry point
    from depending on import order. The module name is the one place this
    package names core.
    """
    if not _core_loaded:
        importlib.import_module(CORE_ADAPTERS)


def _required[P](port: P | None, name: str) -> P:
    if port is None:
        raise RuntimeError(f"the conversations port {name!r} is not registered")
    return port


def access() -> ProjectAccess:
    ensure_core()
    return _required(_registry.access, "access")


def people() -> People:
    ensure_core()
    return _required(_registry.people, "people")


def targets() -> Targets:
    ensure_core()
    return _required(_registry.targets, "targets")


def facts() -> ProjectFacts:
    ensure_core()
    return _required(_registry.facts, "facts")
