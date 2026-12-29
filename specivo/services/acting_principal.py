"""Who is acting in this request, MCP tool call or task, and for whom.

Provenance records more than "an agent did it": for an agent or a model run it
records the person acted for, or that the run was autonomous. This module
resolves that once and holds it in a context variable, so writers
(:func:`specivo.services.provenance.stamp`, ``JournalService``) read it
instead of taking it as an argument, and no call site can forget it.

Resolution (:func:`resolve`)
----------------------------
=====================================================  ===========  ==============  ==========
How the write arrives                                  actor        on behalf of    autonomous
=====================================================  ===========  ==============  ==========
A person's own API key (REST or MCP)                   the person   the person      no
A service account's key, ``works_for_id`` set          the account  works_for_id    no
A service account's key, no ``works_for_id``           the account  --              yes
A signed-in browser session                            no principal: the writer is the person
                                                       (:func:`sign_in` marks it)
A Celery task started by a person (:func:`for_user`)   --           that person     no
A Celery task nobody started (:func:`autonomous`)      --           --              yes
Code that set none of the above                        nothing is claimed: ``unknown``
=====================================================  ===========  ==============  ==========

A write as a stored service account with no API key runs under
:func:`as_account`: the account's own principal, for its ``works_for_id``
person or autonomous, with no key. Work saved for a person and done later
(the recurring generator writing as a pattern's author) runs under
:func:`as_saved_account`, for the person recorded at the save; the caller
refuses the work while the account works for somebody else.

A person is never assumed: a write counts as the person's own only when
:func:`sign_in` marked that person for the request (``authenticate_request``
does, for a browser session or a login token). A login token is not a
browser, though: where only a person at the browser may act (link
confirmation as a person, the agent confirmation setting, redacting and
purging transcript text and reading what a redaction hid), a token counts
like a key (:func:`in_browser`, ``specivo.services.browser_session``). Code outside a request (a
Celery task, a command, startup code) that sets neither a principal nor a
signed-in person gets origin ``unknown``
(:func:`specivo.services.provenance.stamp`).

The value is a snapshot: changing ``works_for_id`` later does not rewrite
what was written.

"Autonomous" is only ever an administrator's choice (no ``works_for_id``),
never a fallback. The person cannot be deleted while an agent works for them
(``fk_users_works_for_id`` is ``ON DELETE NO ACTION``), and a key of an agent
whose person is missing, deactivated, locked or otherwise not active is
refused as a whole (:func:`activate_checked`, 403
``on_behalf_of_inactive``, audited): the agent opens nothing and writes
nothing until an administrator reassigns it or makes it autonomous, with no
exception: a reporter's usage or activity push is refused too.

Lifetime
--------
Set right after an API key authenticates (``authenticate_request`` for REST,
the MCP tool session helper for MCP, both through :func:`activate_checked`),
next to the key's project limit
(``specivo.services.api_key_scope``), and reset with it: by
``ApiKeyScopeMiddleware`` around every HTTP request and by the MCP helper
around every tool call. The signed-in person (:func:`sign_in`) has the same
lifetime. Nothing a caller sends sets it; there is no request
parameter for origin or "on behalf of".

The guard (:func:`require`)
---------------------------
An agent never exceeds the person it acts for. With a personal key that holds
by construction. For a service account that works for a person, every write
path that stamps provenance calls :func:`require`: the actor **and** the
person must hold the permission and see every item, and the person must be
active; else 403 ``on_behalf_of_not_permitted`` or ``on_behalf_of_inactive``,
audited without naming any item.

Administrator rights
--------------------
An administrator service account keeps its admin rights only while the
person it works for is an administrator too (:func:`admin_held_back`; the
person's flag is read with the person by :func:`require_active_person`). For
any other person every admin shortcut is off (``api_key_scope.acts_as_admin``,
``is_global_admin``, ``admin_reaches``): the agent acts with its own roles,
and the administrators-only API refuses it with 403
``on_behalf_of_not_permitted``, audited (:func:`refuse_held_back_admin`). An
autonomous administrator agent keeps its rights. As defence in depth, a
service account working for a person that is signed in with no principal (no
path gives one a session today) has its admin rights held back too, without
reading the person (:func:`admin_held_back`). Code that judges stored
accounts rather than the caller (notification recipients) uses the same rule:
:func:`account_holds_admin` for one account, :func:`account_holds_admin_clause`
in SQL for a set.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NoReturn

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import aliased

from specivo.core.database import identity_session
from specivo.core.exceptions import AppError

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.auth import ApiKey
    from specivo.models.user import User
    from specivo.services.permission_service import Permission

#: An item a guarded write touches: ``("issue", id)`` or ``("wiki_page", id)``.
Item = tuple[str, int]

CODE_NOT_PERMITTED = "on_behalf_of_not_permitted"
CODE_INACTIVE = "on_behalf_of_inactive"
#: The permission an audited refusal names when an agent's administrator rights are held back.
ADMIN_PERMISSION = "admin"


@dataclass(frozen=True, slots=True)
class ActingPrincipal:
    """The acting principal of one request, tool call or task.

    ``actor_id`` is the authenticated user (None for a task's model or rule
    run), ``api_key_id`` and ``agent_session_id`` the key and agent session it
    came through, ``on_behalf_of_id`` the person acted for, ``autonomous``
    true when nobody is. ``person_is_admin`` says whether that person is an
    administrator, as last read from the database (:func:`require_active_person`);
    it starts False, so an agent whose person was never read holds no admin
    rights (:func:`admin_held_back`).
    """

    actor_id: int | None
    api_key_id: int | None = None
    agent_session_id: int | None = None
    on_behalf_of_id: int | None = None
    autonomous: bool = False
    person_is_admin: bool = False

    @property
    def acts_for_someone_else(self) -> bool:
        """Whether the person acted for differs from the actor (a service account working for a person)."""
        return self.on_behalf_of_id is not None and self.on_behalf_of_id != self.actor_id


_current: ContextVar[ActingPrincipal | None] = ContextVar("specivo_acting_principal", default=None)
#: The person signed in for this request (browser session or login token), set by :func:`sign_in`.
_signed_in: ContextVar[int | None] = ContextVar("specivo_signed_in_user", default=None)
#: Whether that person signed in with a login token (Bearer, or the cookie without its browser binding).
_by_token: ContextVar[bool] = ContextVar("specivo_signed_in_by_token", default=False)

#: What :func:`start_context` returns and :func:`end_context` restores.
ContextTokens = tuple[Token[ActingPrincipal | None], Token[int | None], Token[bool]]


def current() -> ActingPrincipal | None:
    """The acting principal of this call, or None (a browser session, or code outside any request)."""
    return _current.get()


def sign_in[U: User](user: U, *, by_token: bool = False) -> U:
    """Mark *user* as the person signed in for this request (dropped with :func:`end_context`); return it.

    Called by ``authenticate_request`` for a browser session or, with
    *by_token*, a login token, never for an API key. Only with this mark does
    a write without a principal count as the person's own act.

    A login token is the person's identity, but not proof that the person is
    at a browser: anything that holds the token (a script, an agent given it)
    sends it, as a Bearer header or as the cookie (a browser also has the
    binding: ``specivo.core.browser_binding``). So where a person must act in
    the browser (confirming links as a person, letting agents confirm them) a
    token counts like a key (:func:`in_browser`, :func:`through_key_or_token`).
    """
    _signed_in.set(user.id)
    _by_token.set(by_token)
    return user


def signed_in_user_id() -> int | None:
    """The authenticated user of the current HTTP request, when using a session or JWT."""
    return _signed_in.get()


def is_signed_in(user_id: int) -> bool:
    """Whether *user_id* is the signed-in person of this request and no principal is current."""
    return _current.get() is None and _signed_in.get() == user_id


def in_browser(user_id: int) -> bool:
    """Whether *user_id* is signed in with a browser session (:func:`is_signed_in`, not with a login token)."""
    return is_signed_in(user_id) and not _by_token.get()


def through_key(user_id: int) -> bool:
    """Whether *user_id* acts through an API key in this call (a person's own key or an agent's)."""
    principal = principal_for(user_id)
    return principal is not None and principal.api_key_id is not None


def through_key_or_token(user_id: int) -> bool:
    """Whether *user_id* acts through an API key or a login token: anything but a browser session.

    Code with no request (no principal, nobody signed in) is neither.
    """
    return through_key(user_id) or (is_signed_in(user_id) and _by_token.get())


@contextmanager
def signed_in(user_id: int, *, by_token: bool = False) -> Iterator[None]:
    """Run a block as *user_id*'s signed-in session (tests, and code acting for a person outside a request)."""
    token = _signed_in.set(user_id)
    channel = _by_token.set(by_token)
    try:
        yield
    finally:
        _by_token.reset(channel)
        _signed_in.reset(token)


def principal_for(user_id: int) -> ActingPrincipal | None:
    """The current principal when *user_id* is its actor, else None (somebody else writes)."""
    principal = _current.get()
    if principal is None or principal.actor_id != user_id:
        return None
    return principal


def person_acted_for(actor_id: int) -> int | None:
    """The person *actor_id* works for in the current principal, when it acts for somebody else; else None.

    What an issue records as ``on_behalf_of_id`` when it is created: set only
    for a service account working for a person (through its key, or as a
    recurring pattern's author under :func:`as_account`), never for a person's
    own key, an autonomous agent or a signed-in session.
    """
    principal = principal_for(actor_id)
    if principal is None or not principal.acts_for_someone_else:
        return None
    return principal.on_behalf_of_id


@dataclass(frozen=True, slots=True)
class ReadBinding:
    """The person whose read rights bind an agent in this call (:func:`read_binding`).

    ``person`` is None when that person is missing or not active: the agent then reads nothing.
    """

    person: User | None


async def read_binding(session: AsyncSession, user: User) -> ReadBinding | None:
    """The person whose read rights also bind *user* in this call, or None when nobody's do.

    An agent never reads more than the person it acts for: when *user* is the
    current principal's actor and acts for somebody else, every read rule
    (issues, users, project permissions to view, excerpts, meetings) is the
    intersection of the agent's rule and the person's. A person, a person's
    own key, an autonomous agent and a signed-in session are not bound.
    The person is read from the session's identity map (a request reads it
    when its key authenticates, :func:`activate_checked`).
    """
    principal = principal_for(user.id)
    if principal is None or not principal.acts_for_someone_else:
        return None
    from specivo.models.user import User as UserModel

    person = await identity_session(session).get(UserModel, principal.on_behalf_of_id)
    if person is None or person.status != "active" or person.is_system_principal:
        return ReadBinding(None)
    return ReadBinding(person)


def resolve(user: User, api_key: ApiKey, agent_session_id: int | None = None) -> ActingPrincipal:
    """The principal of a call authenticated with *api_key* (owned by *user*); see the module table."""
    if user.is_service_account:
        works_for = user.works_for_id
        return ActingPrincipal(
            actor_id=user.id,
            api_key_id=api_key.id,
            agent_session_id=agent_session_id,
            on_behalf_of_id=works_for,
            autonomous=works_for is None,
        )
    return ActingPrincipal(
        actor_id=user.id, api_key_id=api_key.id, agent_session_id=agent_session_id, on_behalf_of_id=user.id
    )


def activate(user: User, api_key: ApiKey, agent_session_id: int | None = None) -> ActingPrincipal:
    """Resolve the principal of an API key call and make it the current one (reset by the caller's context)."""
    principal = resolve(user, api_key, agent_session_id)
    _current.set(principal)
    return principal


async def activate_checked(
    session: AsyncSession, user: User, api_key: ApiKey, agent_session_id: int | None = None
) -> ActingPrincipal:
    """:func:`activate`, then :func:`require_active_person`: how every API key call starts.

    No call is exempt, a reporter's ingest push included: usage attributed on
    behalf of a person who is gone would reopen the gap. A 403 stops the
    reporter's push without marking anything delivered, so it sends the
    records again on a later run, while the AI tool still keeps the logs they
    come from.
    """
    principal = activate(user, api_key, agent_session_id)
    await require_active_person(session, user, principal)
    return _current.get() or principal


async def require_active_person(session: AsyncSession, actor: User, principal: ActingPrincipal) -> None:
    """Refuse every call of an agent whose person is missing or not active (403 ``on_behalf_of_inactive``).

    A no-op unless *principal* acts for somebody else. The agent never falls
    back to its own rights: it opens nothing and writes nothing until an
    administrator reassigns it or makes it autonomous. The person is read
    afresh, so a deactivation takes effect on the next call. Audited like a
    refused write, without a permission or a project.

    It also records on the current principal whether the person is an
    administrator (:func:`admin_held_back`), so a demotion takes effect on
    the next call too.
    """
    if not principal.acts_for_someone_else:
        return
    from specivo.models.user import User as UserModel

    person = await identity_session(session).get(UserModel, principal.on_behalf_of_id, populate_existing=True)
    if person is not None and person.status == "active" and not person.is_system_principal:
        _note_person(principal, person)
        return
    await refuse(session, actor, principal, None, None, CODE_INACTIVE)


def _note_person(principal: ActingPrincipal, person: User) -> None:
    """Record on the current principal, when it is *principal*, whether its person *person* is an administrator."""
    if _current.get() is principal and principal.person_is_admin != person.is_admin:
        _current.set(replace(principal, person_is_admin=person.is_admin))


def admin_held_back(user: User) -> ActingPrincipal | None:
    """The current principal when it denies *user* their administrator rights, else None.

    An administrator service account working for a person who is not an
    administrator acts with no admin rights at all: an agent never exceeds
    its person. Every admin shortcut reads this through
    ``api_key_scope.acts_as_admin`` (``is_global_admin``, ``admin_reaches``).
    An administrator agent working for an administrator, an autonomous one,
    a person's own key and a signed-in session keep their rights.
    """
    if not user.is_admin:
        return None
    principal = principal_for(user.id)
    if principal is None:
        return _signed_in_agent(user)
    if not principal.acts_for_someone_else or principal.person_is_admin:
        return None
    return principal


def _signed_in_agent(user: User) -> ActingPrincipal | None:
    """Defence in depth: a service account working for a person, signed in with no principal, is held back.

    No path gives a service account a session today (password, reset, SSO
    and email change all refuse it). Should one appear, the agent would act
    with no principal, and so with its raw admin flag. Its person is not read
    here (this check is synchronous), so it fails closed: the agent's admin
    rights are held back as if its person were not an administrator. Only the
    signed-in account itself is concerned; a check of another stored account
    keeps its own rules (:func:`account_holds_admin`).
    """
    if not user.is_service_account or user.works_for_id is None:
        return None
    if _current.get() is not None or _signed_in.get() != user.id:
        return None
    return saved_principal(user, user.works_for_id)


async def account_holds_admin(session: AsyncSession, user: User) -> bool:
    """Whether stored user *user* holds admin rights for work done with no principal (a task, a webhook).

    The rule of :func:`admin_held_back` for code that acts as a stored user
    outside its request: an administrator service account counts as one only
    while the person it works for is an active administrator.
    """
    if not user.is_admin:
        return False
    if not user.is_service_account or user.works_for_id is None:
        return True
    from specivo.models.user import User as UserModel

    person = await session.get(UserModel, user.works_for_id, populate_existing=True)
    return person is not None and person.is_admin and person.status == "active"


def account_holds_admin_clause() -> ColumnElement[bool]:
    """SQL form of :func:`account_holds_admin` over the ``users`` rows of the enclosing query.

    For set queries over stored accounts (notification recipients): true for
    an administrator unless it works for a person who is not an active
    administrator. Only a service account can have ``works_for_id`` (check
    ``ck_users_works_for_agent``), so a person keeps their flag as it is.
    It correlates to the unaliased ``users`` entity of the enclosing query.
    """
    from specivo.models.user import User as UserModel

    person = aliased(UserModel, name="admin_person")
    person_is_admin = exists(
        select(person.id).where(person.id == UserModel.works_for_id, person.is_admin, person.status == "active")
    )
    return and_(UserModel.is_admin, or_(UserModel.works_for_id.is_(None), person_is_admin))


async def admin_account_ids(session: AsyncSession, user_ids: Collection[int]) -> set[int]:
    """The ids among *user_ids* of stored accounts that hold admin rights (:func:`account_holds_admin_clause`)."""
    if not user_ids:
        return set()
    from specivo.models.user import User as UserModel

    stmt = select(UserModel.id).where(UserModel.id.in_(list(user_ids)), account_holds_admin_clause())
    return set((await session.execute(stmt)).scalars())


async def account_holds(session: AsyncSession, user: User, permission: Permission | str, project_id: int) -> bool:
    """Whether stored user *user* holds *permission* in *project_id* for work done in *user*'s name.

    For code that acts as a stored user who is not the caller (a scheduled
    run, a repository delivery, a repository's scope read in a request,
    where the caller's key limit then applies too) the rule of an agent's
    request: a service account working for
    a person holds the permission only while that person is active and holds
    it too, and its administrator rights count only while the person is an
    active administrator (:func:`account_holds_admin`). An autonomous
    account and a person keep their own rights. An account that is not
    active itself holds nothing.
    """
    from specivo.services.permission_service import check_permission

    if user.status != "active" or user.is_system_principal:
        return False
    if await account_holds_admin(session, user):
        return True
    with as_account(user):
        if await person_refusal(session, user, permission, project_id) is not None:
            return False
        return await check_permission(user, project_id, permission, session)


async def refuse_held_back_admin(session: AsyncSession, user: User) -> None:
    """Refuse an administrators-only call (403 ``on_behalf_of_not_permitted``, audited) when :func:`admin_held_back`.

    A no-op otherwise: the caller then refuses a non-admin its own way.
    """
    principal = admin_held_back(user)
    if principal is not None:
        await refuse(session, user, principal, ADMIN_PERMISSION, None, CODE_NOT_PERMITTED)


async def audit_held_back_admin(session: AsyncSession, user: User) -> None:
    """Audit, without raising, an administrators-only read :func:`admin_held_back` denies (the caller answers 404)."""
    principal = admin_held_back(user)
    if principal is not None:
        await audit_refusal(session, user, principal, ADMIN_PERMISSION, None, CODE_NOT_PERMITTED)


def start_context() -> ContextTokens:
    """Start a call with no principal and nobody signed in; pass the tokens to :func:`end_context`."""
    return _current.set(None), _signed_in.set(None), _by_token.set(False)


def end_context(tokens: ContextTokens) -> None:
    """Restore the principal and signed-in person that were current before :func:`start_context`."""
    principal_token, signed_in_token, by_token_token = tokens
    _by_token.reset(by_token_token)
    _signed_in.reset(signed_in_token)
    _current.reset(principal_token)


@contextmanager
def bound(principal: ActingPrincipal | None) -> Iterator[ActingPrincipal | None]:
    """Run a block with *principal* as the current one, restoring the previous one afterwards."""
    token = _current.set(principal)
    try:
        yield principal
    finally:
        _current.reset(token)


def for_refusal_audit(actor: User) -> AbstractContextManager[ActingPrincipal | None]:
    """Evaluate the actor's own rights for a refusal audit, retaining the API key's scope."""
    principal = principal_for(actor.id)
    if principal is not None and principal.acts_for_someone_else:
        principal = replace(principal, on_behalf_of_id=None, autonomous=True)
    return bound(principal)


def for_user(user_id: int) -> AbstractContextManager[ActingPrincipal | None]:
    """A task started by *user_id*: model and rule runs act on that person's behalf."""
    return bound(ActingPrincipal(actor_id=None, on_behalf_of_id=user_id))


def autonomous() -> AbstractContextManager[ActingPrincipal | None]:
    """A task nobody started (a sweep, the scheduler): its writes are autonomous."""
    return bound(ActingPrincipal(actor_id=None, autonomous=True))


def people_acted_for(actor: User) -> set[int]:
    """The people *actor* acts for in this call: what it may not decide for them as if they decided it.

    The person of the current key principal (an agent working for a person)
    and, for a service account, the person it works for now, also with no
    principal. Empty for a person or an autonomous agent. An administrator
    agent may not, for example, decide its own person's reimbursement claim.
    """
    people = {actor.works_for_id} if actor.is_service_account and actor.works_for_id is not None else set()
    person = person_acted_for(actor.id)
    if person is not None:
        people.add(person)
    return people


def account_person_id(user: User) -> int | None:
    """The person *user* works for now: a service account's ``works_for_id``, None for a person.

    What a stored snapshot of "the person this agent worked for" records
    (a recurring pattern's ``author_person_id`` and ``last_writer_person_id``).
    """
    return user.works_for_id if user.is_service_account else None


def account_principal(user: User) -> ActingPrincipal | None:
    """The principal of a write by *user* with no API key: a service account's own, else None.

    A service account acts for its ``works_for_id`` person, or autonomously
    when it has none; a person gets None, so their writes keep their own
    rules. The value is read when called (a snapshot, like :func:`resolve`).
    """
    return saved_principal(user, account_person_id(user))


def saved_principal(user: User, person_id: int | None) -> ActingPrincipal | None:
    """The principal of a write by service account *user* for *person_id*, recorded earlier; None for a person.

    For work saved for a person and done later (a recurring pattern's
    generation): the agent acts for the person it worked for at the save,
    autonomously when that was nobody. The caller makes sure the agent still
    works for that person before it writes anything.
    """
    if not user.is_service_account:
        return None
    return ActingPrincipal(actor_id=user.id, on_behalf_of_id=person_id, autonomous=person_id is None)


def as_account(user: User) -> AbstractContextManager[ActingPrincipal | None]:
    """Run a write by *user* outside a request under its principal (:func:`account_principal`).

    For code that writes as a stored user with no API key: the recurring
    generator (a pattern's author) today, the repository webhook (a commit's
    author) next. For a service account working for a person, the guards
    (:func:`require`, ``agent_write_guard``) then check that person, and the
    history names them. Nothing is checked on entry: the caller runs
    :func:`require_active_person` (refusing) or :func:`person_refusal` (not
    refusing). For a person the current principal is left as it is.
    """
    return _as_principal(account_principal(user))


def as_saved_account(user: User, person_id: int | None) -> AbstractContextManager[ActingPrincipal | None]:
    """:func:`as_account`, for the person *user* worked for when the work was saved (:func:`saved_principal`)."""
    return _as_principal(saved_principal(user, person_id))


@contextmanager
def _as_principal(principal: ActingPrincipal | None) -> Iterator[ActingPrincipal | None]:
    """Run a block under *principal*; with None, leave the current principal as it is."""
    if principal is None:
        yield None
        return
    with bound(principal):
        yield principal


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------


class OnBehalfOfError(AppError):
    """403: the person an agent acts for may not make this change, or is not active."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code=code, message=message, status_code=403)


async def require(
    session: AsyncSession,
    actor: User,
    permission: Permission | str,
    project_id: int,
    items: Iterable[Item],
    *,
    check_actor: bool = True,
) -> None:
    """Refuse a write the person an agent acts for could not make themselves.

    A no-op unless *actor* is the current principal's actor and acts for
    somebody else (a service account working for a person). Then the actor
    and the person must both hold *permission* in *project_id* and see every
    item, and the person must be active (*check_actor* False: the caller
    already checked the actor by its own rule, which may differ). A refusal
    is audited with the permission and the person, never with the items.
    """
    principal = principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    wanted = list(items)
    code = await _refusal_code(session, actor if check_actor else None, principal, permission, project_id, wanted)
    if code is not None:
        await refuse(session, actor, principal, permission, project_id, code)


async def person_refusal(
    session: AsyncSession,
    actor: User,
    permission: Permission | str,
    project_id: int,
    items: Iterable[Item] = (),
) -> str | None:
    """The code :func:`require` would refuse *actor*'s person with (``check_actor=False``), or None; audits nothing.

    For a caller that does not raise on a refusal but records it (the
    recurring generator skips an occurrence) and audits it itself with
    :func:`audit_refusal`. None unless *actor* is the current principal's
    actor acting for somebody else. The person is read afresh (a long run
    in one session sees a deactivation at once).
    """
    principal = principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return None
    return await _refusal_code(session, None, principal, permission, project_id, list(items), fresh=True)


async def _refusal_code(
    session: AsyncSession,
    actor: User | None,
    principal: ActingPrincipal,
    permission: Permission | str,
    project_id: int,
    items: list[Item],
    *,
    fresh: bool = False,
) -> str | None:
    """Why *principal*'s person (and *actor*, when given) may not write: a refusal code, or None.

    *fresh* reads the person from the database even when the session holds them already.
    """
    from specivo.models.user import User as UserModel
    from specivo.services.permission_service import check_permission

    person = await identity_session(session).get(UserModel, principal.on_behalf_of_id, populate_existing=fresh)
    if person is None or person.status != "active" or person.is_system_principal:
        return CODE_INACTIVE
    _note_person(principal, person)
    for user in (person,) if actor is None else (actor, person):
        if not await check_permission(user, project_id, permission, session) or not await sees_all(
            session, user, items
        ):
            return CODE_NOT_PERMITTED
    return None


async def sees_all(session: AsyncSession, user: User, items: list[Item]) -> bool:
    """Whether *user* may see every item of *items* (issue and wiki page visibility)."""
    from specivo.services.entity_link_reader import GraphReader

    reader = GraphReader(session, user)
    await reader.load(items)
    return all(reader.visible(item) for item in items)


async def refuse(
    session: AsyncSession,
    actor: User,
    principal: ActingPrincipal,
    permission: Permission | str | None,
    project_id: int | None,
    code: str,
) -> NoReturn:
    """Audit the refusal (:func:`audit_refusal`) and raise :class:`OnBehalfOfError` with *code*."""
    await audit_refusal(session, actor, principal, permission, project_id, code)
    raise refusal_error(code)


def refusal_error(code: str, *, reading: bool = False) -> OnBehalfOfError:
    """The :class:`OnBehalfOfError` of a refusal with *code*, unaudited (:func:`refuse` audits it first).

    *reading*: the refusal of a read (``agent_read_guard``), worded for one.
    """
    from specivo.core.i18n import gettext as _

    if code == CODE_INACTIVE:
        return OnBehalfOfError(code, _("The person this agent works for is not active."))
    if reading:
        return OnBehalfOfError(code, _("The person this agent works for may not see this."))
    return OnBehalfOfError(code, _("The person this agent works for may not make this change."))


async def audit_refusal(
    session: AsyncSession,
    actor: User,
    principal: ActingPrincipal,
    permission: Permission | str | None,
    project_id: int | None,
    code: str,
    *,
    extra: dict[str, Any] | None = None,
    resource: tuple[str, int] | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Audit a refusal on behalf of a person: ``on_behalf_of_refused``, throttled, never in the caller's transaction.

    The row names the actor, the project and the permission (None for a whole
    call refused), and in ``details`` the reason code, the person acted for
    and the API key, plus *extra* (``works_for``, the agent's current person,
    for ``on_behalf_of_reassigned``) and *details*; the IP address, request id
    and user agent come from the bound audit context. *resource*
    (``(resource_type, resource_id)``) names the item the refusal was about,
    for a refusal that is not a call's (the recurring generator names the
    pattern whose run was refused); *details* describe it further
    (``author_id``, ``via``).

    An agent that keeps retrying would write a row per call, so the rows are
    throttled per actor, API key, reason, project, permission, *resource*,
    *extra* and *details* (so a second reassignment is never folded into the
    first, nor one pattern's refusal into another's, nor a refusal under a
    new author or through another writer into the one before): one a
    minute, the next one carrying how many were left out and their
    distinct addresses (``details["suppressed"]``, ``details["ips"]``;
    ``specivo.services.audit_throttle``), or, when the agent stops, a
    summary row written by the throttle's sweep. So
    every project and permission an agent was refused for shows in the
    trail, with the time of its first refusal; only repeats of the same
    refusal are counted instead of written. The keys stay bounded: a
    project here is one the agent reached (an unknown one is refused
    before), permissions are a fixed set, and a resource is one the agent
    wrote. In a request the row is kept back
    and written after the response by the request's audit flush, so the
    refusal holds no second connection and costs the same before the
    response whether a row is written or not. Elsewhere it goes through a
    session of its own (the caller's transaction is rolled back with the
    refusal). A failing audit write is logged; the refusal stands.
    """
    from specivo.services import audit_throttle
    from specivo.services.security_audit_service import AuditEvent

    resource_type, resource_id = resource if resource is not None else (None, None)
    await audit_throttle.write(
        session,
        _refusal_key(
            AuditEvent.ON_BEHALF_OF_REFUSED,
            actor,
            principal,
            permission,
            project_id,
            code,
            resource,
            {**(extra or {}), **(details or {})},
        ),
        AuditEvent.ON_BEHALF_OF_REFUSED,
        user_id=actor.id,
        project_id=project_id,
        permission=None if permission is None else str(permission),
        resource_type=resource_type,
        resource_id=resource_id,
        details={
            "reason": code,
            "on_behalf_of": principal.on_behalf_of_id,
            "api_key_id": principal.api_key_id,
            **(details or {}),
            **(extra or {}),
        },
    )


def _refusal_key(
    event: str,
    actor: User,
    principal: ActingPrincipal,
    permission: Permission | str | None,
    project_id: int | None,
    code: str,
    resource: tuple[str, int] | None,
    described: dict[str, Any],
) -> str:
    """The throttle key of :func:`audit_refusal`: per actor, key, reason, project, permission, resource, *described*.

    *described* is the refusal's ``extra`` and ``details`` (a pattern's
    ``author_id`` and ``via``), so a refusal under another author or through
    another writer starts a row of its own.
    """
    key = f"{event}:{actor.id}:{principal.api_key_id or '-'}:{code}:{project_id or '-'}:{permission or '-'}"
    if resource is not None:
        key += f":{resource[0]}={resource[1]}"
    return key + "".join(f":{name}={value}" for name, value in sorted(described.items()))


# The listeners recording the person on journals, files and time entries register with this module.
from specivo.services import acted_for_stamps  # noqa: E402, F401
