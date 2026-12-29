"""What conversations need from core, as seven ports: the only way this package asks core anything.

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
    in (module on, within an API key's project limit), one grant for the
    actor and one for the acted-for person, the module state, one permission in
    one project, the "on behalf of" guard of a write, and who may open a
    project's conversations at all (the audience of live events).
:class:`People`
    Users and external participants as a reader may see them: display names
    ("Someone" for a user the reader may not list), active state, which ids
    still exist (users, API keys, agent sessions, external participants),
    the candidates speaker matching may name, and the external participant
    directory (find, create, names).
:class:`Targets`
    Whether an issue or a wiki page is visible to, and editable by, an actor, and how it is shown.
:class:`ProjectFacts`
    Key, search language and state of projects; a project missing from the
    answer is gone. Also a project's rules for requests, with its working
    hours, and who the instance says records its chats.
:class:`Clients`
    The clients of a project: what a chat shows of its client, and whether an
    actor may give a chat one.
:class:`Journal`
    The audit log and the live events: what happened to a conversation that
    owns itself (a chat), and to the sources that feed them, in ids and
    codes, never text.

:class:`EmbeddingModels`
    Embedding: told which new chunks of the search index want a vector. Core
    runs the models and stores what they make through this package's facade.

The actor type is core's ``User``, imported for type checking only: an actor
is an object handed in by the caller, never loaded or queried here.
"""

from __future__ import annotations

import importlib
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

if TYPE_CHECKING:
    from specivo.conversations.models.history_import import HistoryImport
    from specivo.conversations.schemas.people import ClientRefOut, ExternalParticipantOut, ParticipantUserOut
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
    """What conversations read of a project; no *search_language*: the instance's. *active*: not closed or archived."""

    id: int
    key: str
    search_language: str | None
    active: bool = True


class Calendar(Protocol):
    """Counts the hours somebody works (core's ``working_hours.WorkCalendar``)."""

    def add(self, start: datetime, amount: timedelta) -> datetime:
        """When *amount* of working time has passed after *start*."""
        ...

    def between(self, start: datetime, end: datetime) -> timedelta:
        """The working time from *start* to *end*; none when *end* comes first."""
        ...


@dataclass(frozen=True, slots=True)
class RequestRules:
    """How a project turns client messages of its chats into requests (``services/request_bursts.py``)."""

    #: Whether every client message opens or extends one; else only a person or an agent marks them.
    every_client_message: bool = True
    #: Whether an answered request still needs an issue.
    requires_issue: bool = False
    #: Whether a staff reaction to a message counts as an answer.
    reaction_answers: bool = False
    #: How long a request may wait for an answer, and, with ``requires_issue``, for an issue.
    gap: timedelta = timedelta(hours=4)
    issue_gap: timedelta = timedelta(hours=24)
    #: What the gaps are counted in; None: plain hours.
    calendar: Calendar | None = None

    def after(self, start: datetime, gap: timedelta) -> datetime:
        return start + gap if self.calendar is None else self.calendar.add(start, gap)

    def between(self, start: datetime, end: datetime) -> timedelta:
        return max(end - start, timedelta(0)) if self.calendar is None else self.calendar.between(start, end)


@dataclass(frozen=True, slots=True)
class TargetRef:
    """An issue or a wiki page as a reader who may see it is shown it."""

    ref: str
    title: str
    url: str


@dataclass(frozen=True, slots=True)
class Grant:
    """The projects in which one viewer may open conversations of a kind; ``admin`` opens every one of them there."""

    user_id: int
    project_ids: frozenset[int]
    admin: bool = False


@dataclass(frozen=True, slots=True)
class Audience:
    """Stored accounts that reach a project's conversations: administrators, and holders of the view permission."""

    admins: frozenset[int] = frozenset()
    holders: frozenset[int] = frozenset()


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

    async def grants(self, session: AsyncSession, actor: User, kind: str) -> list[Grant]:
        """Where *actor*, and then the person an agent acts for, may open conversations of *kind*.

        One grant each, *actor*'s own first; a conversation is open when every
        grant opens it. Never empty: a person who is missing or not active is
        a grant of no project. Per project only: the reader still applies the
        conversation's own access and members (``conversations.access``).
        """
        ...

    async def own_grant(self, session: AsyncSession, actor: User, kind: str) -> Grant:
        """*actor*'s grant by its own roles alone, as if it acted for nobody. For audit; never a read check."""
        ...

    async def audience(
        self, session: AsyncSession, project_id: int, kind: str, permission: str | None = None
    ) -> Audience:
        """The active accounts that may open conversations of *kind* in the project; empty with the module off.

        With *permission*, the holders are those of that one instead.

        Regardless of any API key limit or acting principal: recipients of live events, never a read check.
        """
        ...

    async def audiences(self, session: AsyncSession, project_ids: set[int], kind: str) -> dict[int, Audience]:
        """Batch the stored-account view audiences of projects with the module enabled."""
        ...

    async def require_write(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> None:
        """The "on behalf of" guard: an agent and its person must both hold *permission* (403, audited).

        A no-op for anyone but an agent acting for a person.
        """
        ...

    async def person_allows(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> bool:
        """Whether :meth:`require_write` would let the person an agent acts for pass; raises and audits nothing.

        True for anyone but an agent acting for a person.
        """
        ...

    async def audit_person_refusal(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> None:
        """Record that an agent's write was stopped by the person it acts for; throttled, never what it was about."""
        ...

    def person_refusal(self) -> Exception:
        """The 403 an agent gets for a write its person may not make."""
        ...

    async def refresh_write_actor(self, session: AsyncSession, actor: User) -> User:
        """Reload *actor* under the conversation's lock, validate its channel and discard cached grants."""
        ...

    async def require_person(self, session: AsyncSession, actor: User) -> None:
        """403 when *actor* is an agent whose person is not active any more; reads afresh whether they administer."""
        ...

    def forget_cached(self, session: AsyncSession) -> None:
        """Drop the roles and module answers kept with *session*, so a check under a lock reads them afresh."""
        ...

    async def module_enabled(self, session: AsyncSession, project_id: int, kind: str) -> bool:
        """Whether the module of conversations of *kind* is on in the project."""
        ...

    async def lock_project(self, session: AsyncSession, project_id: int) -> bool:
        """Lock the project's row ``FOR KEY SHARE`` until the transaction ends; False when it is gone.

        What a foreign key would do: a new conversation takes it before it is
        stored, so a concurrent delete of the project waits and then removes
        the conversation too (or the writer sees the project gone).
        """
        ...

    async def has_permission(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> bool:
        """Whether *actor* holds *permission* in the project (the actor alone; no person is consulted)."""
        ...

    async def account_holds(self, session: AsyncSession, user_id: int, project_id: int, permission: str) -> bool:
        """Whether the account *user_id* is active and holds *permission* in the project, read afresh.

        For someone who is not the caller: the person who made a connect code.
        """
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

    async def lock_users(self, session: AsyncSession, user_ids: Iterable[int], *, wait: bool = True) -> set[int]:
        """Those of *user_ids* that exist, their rows locked ``FOR KEY SHARE`` until the transaction ends.

        Without *wait* a row somebody else holds is left out: for a writer that holds other rows already.

        A writer that stores a user id in ``conv`` takes it first: a concurrent
        delete of the user then waits for the writer, and its own clean-up
        sees the row the writer stored (or the writer sees the user gone).
        """
        ...

    async def persons_of(self, session: AsyncSession, user_ids: Iterable[int]) -> dict[int, int]:
        """The person each service account among *user_ids* works for; one that works for nobody is left out."""
        ...

    async def may_be_bot(self, session: AsyncSession, user_id: int) -> bool:
        """Whether *user_id* can be the account of a source: an active service account, and no administrator."""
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

    async def display_name(self, session: AsyncSession, user_id: int) -> str:
        """The name of a user who exists, whoever may list them: only for whom they gave a proof of theirs."""
        ...

    async def usable_ids(self, session: AsyncSession, actor: User, user_ids: set[int]) -> set[int]:
        """Of *user_ids*: active real accounts (service accounts too) *actor*, and an agent's person, may name."""
        ...

    async def nameable_ids(self, session: AsyncSession, actor: User, user_ids: set[int]) -> set[int]:
        """Of *user_ids*: those :meth:`people_out` names to *actor*, active or not."""
        ...

    async def project_members(self, session: AsyncSession, project_id: int, user_ids: Iterable[int]) -> set[int]:
        """Of *user_ids*: active, real people who are members of the project, also through a group."""
        ...

    async def memberships(
        self, session: AsyncSession, project_ids: Iterable[int], user_ids: Iterable[int]
    ) -> set[tuple[int, int]]:
        """``(project id, user id)`` wherever :meth:`project_members` of the project would name the user."""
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
        hold: bool = True,
    ) -> list[Candidate]:
        """The project's external participants every one of *viewers* sees, by id or by lower-cased name.

        With *hold*, key-share-locked (``FOR KEY SHARE``) against a prune, after :meth:`lock_external_changes`.
        """
        ...

    async def hold_externals(self, session: AsyncSession, project_id: int, ids: Iterable[int]) -> set[int]:
        """Of *ids*, the project's external participants that exist, held as by :meth:`external_candidates`.

        Whoever may see them: for a memory of the project, never for an answer to somebody.
        """
        ...

    async def prune_externals(self, session: AsyncSession, project_id: int, ids: Sequence[int]) -> None:
        """Delete those of *ids* that nothing in the project names any more."""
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

    async def users_named(self, session: AsyncSession, viewers: Sequence[User], name: str) -> set[int]:
        """The users of that login or display name (any case), active or not, every one of *viewers* may list.

        One statement whether there is none or none may be named.
        """
        ...

    async def externals_named(self, session: AsyncSession, viewers: Sequence[User], name: str) -> set[int]:
        """The external participants of that name (any case), of any project, every one of *viewers* sees."""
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

    async def described(
        self, session: AsyncSession, actor: User, items: Sequence[TargetItem]
    ) -> dict[TargetItem, TargetRef]:
        """How those of *items* that *actor* may see are shown; the others are left out."""
        ...


class ConversationRef(Protocol):
    """What the journal names a conversation by (``models.Conversation`` has all of it)."""

    id: Any
    project_id: Any
    kind: Any
    number: Any


class ProjectFacts(Protocol):
    """See the module docstring."""

    async def facts(self, session: AsyncSession, project_ids: Iterable[int]) -> dict[int, ProjectFact]:
        """The facts of the projects of *project_ids* that exist."""
        ...

    async def search_config(self, session: AsyncSession, project_id: int) -> str:
        """The full-text configuration the project's text is indexed with (its search language, or the instance's)."""
        ...

    async def request_rules(self, session: AsyncSession, project_ids: Iterable[int]) -> dict[int, RequestRules]:
        """The rules for requests of each of *project_ids*; the defaults for one that sets nothing."""
        ...

    async def retention_days(self, session: AsyncSession, project_ids: Collection[int] | None = None) -> dict[int, int]:
        """The days each project (of *project_ids*, else any) keeps its chats, for those that set a number."""
        ...

    async def notice_details(self, session: AsyncSession) -> dict[str, str | None]:
        """What fills the placeholders of the recording notice (``notice_texts.PLACEHOLDERS``); None: not set."""
        ...


@dataclass(frozen=True, slots=True)
class ClientAttendance:
    """The external participants of a client, and the conversations of the meetings they are participants of."""

    people: frozenset[int]
    conversations: frozenset[int]


class Clients(Protocol):
    """See the module docstring."""

    async def refs(self, session: AsyncSession, project_id: int, client_ids: Iterable[int]) -> dict[int, ClientRefOut]:
        """Those of *client_ids* that are clients of the project now, by id; for readers who may open the chat."""
        ...

    async def may_choose(
        self, session: AsyncSession, actor: User, project_id: int, client_id: int, current: int | None = None
    ) -> bool:
        """Whether *actor* (and an agent's person) sees it as a client of the project, not archived or *current*."""
        ...

    async def find(self, session: AsyncSession, actor: User, key: str) -> tuple[int, set[int]] | None:
        """The client *key* names and the projects it is linked to now in which *actor*, and an agent's person,
        may see its clients; None when there is no such client for them."""
        ...

    async def attended(self, session: AsyncSession, client_id: int, project_ids: Iterable[int]) -> ClientAttendance:
        """The client's people in *project_ids* and the meetings that list them; not a read check."""
        ...


class EmbeddingModels(Protocol):
    """See the module docstring."""

    def queue(self, session: AsyncSession, kind: str, chunk_ids: Sequence[uuid.UUID]) -> None:
        """Embed the chunks once *session* commits, with every model being written; no model is no error."""
        ...


class Journal(Protocol):
    """See the module docstring."""

    async def audit(
        self, session: AsyncSession, conversation: ConversationRef, actor: User, event: str, details: dict[str, Any]
    ) -> None:
        """Write audit *event* (``policy.EVENT_CONVERSATION_*``); *details* hold ids, counts and codes, never text."""
        ...

    async def audit_source(
        self, session: AsyncSession, source_id: int, actor: User, event: str, details: dict[str, Any]
    ) -> None:
        """Write audit *event* about a source (``policy.EVENT_SOURCE_*``); ids, codes and field names only."""
        ...

    async def audit_connect_code(
        self, session: AsyncSession, code_id: int, project_id: int, actor: User, details: dict[str, Any]
    ) -> None:
        """Write that a connect code was made (``policy.EVENT_CONNECT_CODE_CREATED``); never the code."""
        ...

    async def audit_notice_text(
        self, session: AsyncSession, text_id: int | None, actor: User, details: dict[str, Any]
    ) -> None:
        """Write that a recording notice got a new version, or (no *text_id*) its settings changed; never a value."""
        ...

    async def audit_ingest(
        self,
        session: AsyncSession,
        source_id: int,
        conversation: ConversationRef | None,
        actor: User,
        event: str,
        details: dict[str, Any],
    ) -> None:
        """Write audit *event* about a call of a source (``policy.EVENT_INGEST*``), at most one row a minute.

        One per event, source, conversation, account and ``details["code"]``;
        the calls left out are counted in the next row. A refusal's row stays
        though the call is rolled back.
        """
        ...

    async def audit_history_import(
        self, session: AsyncSession, conversation: ConversationRef, record: HistoryImport
    ) -> None:
        """Write that an import of older history ended (``policy.EVENT_HISTORY_IMPORTED``), as whoever started it.

        Its state, counts and range; never text or a name.
        """
        ...

    async def requests_over(
        self, session: AsyncSession, conversation_id: int, reminders: Sequence[int], assignments: Sequence[int]
    ) -> None:
        """What people were told about requests of a chat is done: that *reminders* wait too long, and that
        *assignments* are theirs."""
        ...

    async def request_assigned(
        self, session: AsyncSession, conversation: ConversationRef, request_id: int, assignee_id: int, actor_id: int
    ) -> None:
        """Tell *assignee_id*, who may open the chat and whose account is locked, that a request is theirs now."""
        ...

    async def changed(
        self,
        session: AsyncSession,
        conversation: ConversationRef,
        actor: User,
        readers: Iterable[int],
        fields: Sequence[str],
    ) -> None:
        """Send ``conversation.updated`` (ids and the names in *fields*) to *readers* once the change commits."""
        ...


@dataclass(slots=True)
class _Registry:
    access: ProjectAccess | None = None
    people: People | None = None
    targets: Targets | None = None
    facts: ProjectFacts | None = None
    journal: Journal | None = None
    clients: Clients | None = None
    embedding_models: EmbeddingModels | None = None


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
    journal: Journal | None = None,
    clients: Clients | None = None,
    embedding_models: EmbeddingModels | None = None,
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
    if journal is not None:
        _registry.journal = journal
    if clients is not None:
        _registry.clients = clients
    if embedding_models is not None:
        _registry.embedding_models = embedding_models


@contextmanager
def override(
    *,
    access: ProjectAccess | None = None,
    people: People | None = None,
    targets: Targets | None = None,
    facts: ProjectFacts | None = None,
    journal: Journal | None = None,
    clients: Clients | None = None,
    embedding_models: EmbeddingModels | None = None,
) -> Iterator[None]:
    """Use the given implementations inside the block (tests), then restore the previous ones."""
    ensure_core()
    saved = replace(_registry)
    register(access=access, people=people, targets=targets, facts=facts, journal=journal, clients=clients)
    register(embedding_models=embedding_models)
    try:
        yield
    finally:
        _registry.access, _registry.people = saved.access, saved.people
        _registry.targets, _registry.facts = saved.targets, saved.facts
        _registry.journal, _registry.clients = saved.journal, saved.clients
        _registry.embedding_models = saved.embedding_models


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


def journal() -> Journal:
    ensure_core()
    return _required(_registry.journal, "journal")


def clients() -> Clients:
    ensure_core()
    return _required(_registry.clients, "clients")


def embedding_models() -> EmbeddingModels:
    ensure_core()
    return _required(_registry.embedding_models, "embedding_models")
