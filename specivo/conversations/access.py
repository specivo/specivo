"""Who may open a conversation: the one rule every read of a conversation goes through.

A reader may open a conversation when all of these hold:

1. the project has the module of the conversation's kind on
   (``conversations`` for a chat or a mail conversation, ``meetings`` for a
   meeting's); this binds administrators too;
2. the project is within the authenticating API key's project limit;
3. the reader holds the view permission of that kind there. Administrators
   hold every permission;
4. ``access`` is ``project``, or it is ``members`` and the reader is one of
   the conversation's members or its author. Administrators open every
   conversation; a project manager who is neither does not;
5. for an agent acting for a person: the person may open it too, by rules 1
   to 4, and is active.

Core answers rules 1 to 3 as sets of project ids, one for each viewer (the
port ``ProjectAccess.grants``); rule 4 is a lookup in this schema. So
:func:`visible_conversations_clause` names no core table. A meeting's own
rule (``meeting_visibility.visible_meetings_clause``, in core) gives the same
answer for its conversation, whose ``access`` and members mirror the meeting.

For anyone else the conversation does not exist: reads answer 404, and lists
and counts leave it out. The services that read passages, history, redactions
and speakers trust their caller to have checked this rule.

Writes to a conversation that owns itself (a chat) take the same steps as a
meeting's (``services/meeting_access.py`` in core): :func:`guard` ("on behalf
of", 403), then :func:`recheck_under_lock` (the row lock, and rule 1 to 5
again from fresh rows, 404), and after the change :func:`person_opens` (an
agent must not leave its person outside, 403). A write that only an agent's
person stopped is 404 and audited without naming the conversation
(:func:`audit_hidden_write`).

Who the owners are and who may open the chat (``access``) is for its owners
and administrators (:func:`require_owner`, 403), whatever else the manage
permission allows. An author who is no longer an owner has no such right.

Refs are ``chat:ACME/7`` and ``mail:ACME/3`` (:func:`parse_ref`,
:func:`format_ref`); a meeting's conversation has none, it is reached through
the meeting.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import and_, exists, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import ports
from specivo.conversations.models.conversation import (
    ACCESS_PROJECT,
    KIND_CHAT,
    KIND_EMAIL,
    KIND_MEETING,
    KINDS,
    ROLE_OWNER,
    Conversation,
    ConversationMember,
)
from specivo.conversations.services.conversation_service import lock
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in

if TYPE_CHECKING:
    from specivo.models.user import User

#: The module of chats and mail, and its permissions, as core names them.
MODULE = "conversations"
VIEW = "view_conversations"
MANAGE = "manage_conversations"
DELETE = "delete_conversations"

#: The kinds one module and view permission cover, by the kind core is asked about.
_KINDS_OF_GRANT: dict[str, tuple[str, ...]] = {KIND_MEETING: (KIND_MEETING,), KIND_CHAT: (KIND_CHAT, KIND_EMAIL)}

_SCHEMES: dict[str, str] = {"chat": KIND_CHAT, "mail": KIND_EMAIL}
_SCHEME_OF = {kind: scheme for scheme, kind in _SCHEMES.items()}
_REF = re.compile(r"(?P<scheme>[a-z]+):(?P<key>[a-z][a-z0-9_]{0,127})/(?P<number>[1-9][0-9]{0,8})", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Refs
# ---------------------------------------------------------------------------


class ConversationKey(NamedTuple):
    """What a ref names: a kind, a project key (upper case) and a number."""

    kind: str
    project_key: str
    number: int


def parse_ref(text: str) -> ConversationKey:
    """``chat:ACME/7`` or ``mail:ACME/3`` (any case); ``ValueError`` for anything else. Says nothing about existence."""
    found = _REF.fullmatch(text.strip())
    kind = _SCHEMES.get(found["scheme"].lower()) if found is not None else None
    if found is None or kind is None:
        raise ValueError("A conversation ref is chat:KEY/<number> or mail:KEY/<number>, e.g. chat:ACME/7")
    return ConversationKey(kind, found["key"].upper(), int(found["number"]))


def format_ref(kind: str, project_key: str, number: int) -> str:
    """The ref of a chat or mail conversation; ``KeyError`` for a meeting's, which has none."""
    return f"{_SCHEME_OF[kind]}:{project_key.upper()}/{number}"


# ---------------------------------------------------------------------------
# The read rule
# ---------------------------------------------------------------------------


def conversation_not_found() -> NotFoundError:
    """The one 404 of a conversation the reader may not open, or of a project whose conversations they may not read."""
    return NotFoundError(_("Conversation not found"))


def _grant_clause(grant: ports.Grant) -> ColumnElement[bool]:
    """Rules 1 to 4 for the viewer of *grant*; never NULL, also for a conversation whose author was deleted."""
    if not grant.project_ids:
        return false()
    reachable = id_in(Conversation.project_id, grant.project_ids)
    if grant.admin:
        return reachable
    # An alias, so the clause stays correlated to ``conversations`` inside queries over members.
    mine = aliased(ConversationMember)
    return and_(
        reachable,
        or_(
            Conversation.access == ACCESS_PROJECT,
            Conversation.author_id.is_not_distinct_from(grant.user_id),
            exists(select(mine.id).where(mine.conversation_id == Conversation.id, mine.user_id == grant.user_id)),
        ),
    )


async def _clause(
    session: AsyncSession, user: User, kinds: Sequence[str], *, own_rights: bool = False
) -> ColumnElement[bool]:
    """The rule for *kinds*; *own_rights* leaves out rule 5, also from an agent's roles (never a read check)."""
    parts: list[ColumnElement[bool]] = []
    for asked, covered in _KINDS_OF_GRANT.items():
        wanted = [kind for kind in covered if kind in kinds]
        if not wanted:
            continue
        if own_rights:
            grants = [await ports.access().own_grant(session, user, asked)]
        else:
            grants = await ports.access().grants(session, user, asked)
        # No grant at all would be an empty AND, which is true: refuse instead.
        opens = and_(*(_grant_clause(grant) for grant in grants)) if grants else false()
        parts.append(and_(Conversation.kind.in_(wanted), opens))
    return or_(*parts) if parts else false()


async def visible_conversations_clause(
    session: AsyncSession, user: User, *, kinds: Sequence[str] = KINDS
) -> ColumnElement[bool]:
    """A predicate over ``conv.conversations``: every conversation of *kinds* that *user* may open (rules 1 to 5).

    Always asked for the authenticated user, never for one the caller
    resolved itself: rule 5 follows the call's acting principal.
    """
    return await _clause(session, user, kinds)


async def visible_ids(session: AsyncSession, user: User, ids: Iterable[int]) -> set[int]:
    """The ids among *ids* of the conversations *user* may open."""
    wanted = set(ids)
    if not wanted:
        return set()
    clause = await visible_conversations_clause(session, user)
    return set(await session.scalars(select(Conversation.id).where(id_in(Conversation.id, wanted), clause)))


async def visible_by_ids(session: AsyncSession, user: User, ids: Iterable[int]) -> dict[int, Conversation]:
    """The conversations among *ids* that *user* may open, by id."""
    wanted = set(ids)
    if not wanted:
        return {}
    clause = await visible_conversations_clause(session, user)
    rows = await session.scalars(select(Conversation).where(id_in(Conversation.id, wanted), clause))
    return {row.id: row for row in rows}


async def visible_ids_of_client(
    session: AsyncSession, user: User, client_id: int, project_ids: Iterable[int]
) -> set[int]:
    """The ids of the client's conversations in *project_ids* that *user* may open."""
    clause = await visible_conversations_clause(session, user)
    rows = await session.scalars(
        select(Conversation.id).where(
            Conversation.client_id == client_id, id_in(Conversation.project_id, project_ids), clause
        )
    )
    return set(rows)


async def chats_of_client(
    session: AsyncSession, user: User, client_id: int, project_ids: Iterable[int], offset: int, limit: int
) -> tuple[list[Conversation], int]:
    """The client's chats in *project_ids* that *user* may open, latest activity first, and how many: only those."""
    clause = await visible_conversations_clause(session, user, kinds=(KIND_CHAT,))
    where = (Conversation.client_id == client_id, id_in(Conversation.project_id, project_ids), clause)
    total = int(await session.scalar(select(func.count()).select_from(Conversation).where(*where)) or 0)
    rows = await session.scalars(
        select(Conversation)
        .where(*where)
        .order_by(Conversation.last_message_at.desc().nulls_last(), Conversation.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(rows), total


async def is_visible(session: AsyncSession, conversation: Conversation, user: User) -> bool:
    """Whether *user* may open *conversation* (and, for an agent acting for a person, that person too)."""
    clause = await visible_conversations_clause(session, user, kinds=(conversation.kind,))
    found = await session.scalar(select(Conversation.id).where(Conversation.id == conversation.id, clause))
    return found is not None


async def reader_ids(session: AsyncSession, conversation: Conversation) -> set[int]:
    """Every active account that may open *conversation* now, whatever API key or principal is current.

    The audience of its live events, which carry ids only; never a read check.
    """
    audience = await ports.access().audience(session, conversation.project_id, conversation.kind)
    if conversation.access == ACCESS_PROJECT:
        return audience_readers(conversation, audience, set())
    members = set(
        await session.scalars(
            select(ConversationMember.user_id).where(ConversationMember.conversation_id == conversation.id)
        )
    )
    return audience_readers(conversation, audience, members)


def audience_readers(conversation: Conversation, audience: ports.Audience, members: set[int]) -> set[int]:
    """The project's audience narrowed to who may open this chat, using already loaded members."""
    if conversation.access == ACCESS_PROJECT:
        return set(audience.admins | audience.holders)
    people = members if conversation.author_id is None else members | {conversation.author_id}
    return set(audience.admins) | (audience.holders & people)


async def find(
    session: AsyncSession, user: User, project_id: int, kind: str, number: int, *, audit_as: str | None = None
) -> Conversation:
    """Conversation *number* of *kind* in the project, if *user* may open it; 404 otherwise.

    *audit_as*: the permission of the write that asks; the 404 is then
    recorded when only an agent's person caused it (:func:`audit_hidden_write`).
    """
    clause = await visible_conversations_clause(session, user, kinds=(kind,))
    conversation = await session.scalar(
        select(Conversation)
        .where(Conversation.project_id == project_id, Conversation.kind == kind, Conversation.number == number, clause)
        .execution_options(populate_existing=True)
    )
    if conversation is None:
        if audit_as is not None:
            await audit_hidden_write(session, user, audit_as, project_id, kind, number)
        raise conversation_not_found()
    return conversation


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def acts_for_person(actor: User) -> int | None:
    """The person *actor* acts for in this call when that is somebody else (an agent's person), else None."""
    principal = ports.access().principal(actor)
    if principal is None or principal.on_behalf_of_id is None or principal.on_behalf_of_id == actor.id:
        return None
    return principal.on_behalf_of_id


async def _require_opens(session: AsyncSession, actor: User, permission: str, conversation: Conversation) -> None:
    if not await is_visible(session, conversation, actor):
        await audit_hidden_write(
            session, actor, permission, conversation.project_id, conversation.kind, conversation.number
        )
        raise conversation_not_found()


async def may_write(session: AsyncSession, actor: User, project_id: int, permission: str) -> bool:
    """Whether *actor*, and the person an agent acts for, hold *permission* in the project; refuses nothing.

    The rule of :func:`guard` and of the route's permission check, for what an answer shows.
    """
    core = ports.access()
    return await core.has_permission(session, actor, project_id, permission) and await core.person_allows(
        session, actor, project_id, permission
    )


async def guard(
    session: AsyncSession, actor: User, permission: str, project_id: int, *, conversation: Conversation | None = None
) -> None:
    """Before a write: an agent and its person both hold *permission* (403), and still open *conversation* (404).

    A no-op unless *actor* is an agent acting for a person.
    """
    await ports.access().require_write(session, actor, project_id, permission)
    if conversation is not None and acts_for_person(actor) is not None:
        await _require_opens(session, actor, permission, conversation)


async def recheck_instance_admin(session: AsyncSession, actor: User) -> User:
    """Confirm instance-wide administration, of an agent's person too, after taking a write's locks.

    403 also for an account that may not act any more: what it writes to is no secret to an
    administrator, and a page takes a 404 for a reason to show itself again.
    """
    core = ports.access()
    try:
        actor = await core.refresh_write_actor(session, actor)
    except NotFoundError as exc:
        raise PermissionDeniedError(_("Admin access required")) from exc
    await core.require_person(session, actor)
    if not core.is_instance_admin(actor):
        raise PermissionDeniedError(_("Admin access required"))
    return actor


async def lock_project_for_chat_write(
    session: AsyncSession, actor: User, project_id: int, *, denial_message: str | None = None
) -> User:
    """Lock a project before creating a chat or connect code and recheck the caller's access."""
    core = ports.access()
    if not await core.lock_project(session, project_id):
        raise conversation_not_found()
    actor = await core.refresh_write_actor(session, actor)
    if not await core.module_enabled(session, project_id, KIND_CHAT):
        raise conversation_not_found()
    await _require_write_permission(session, actor, MANAGE, project_id, denial_message=denial_message)
    return actor


async def _require_write_permission(
    session: AsyncSession, actor: User, permission: str, project_id: int, *, denial_message: str | None = None
) -> None:
    core = ports.access()
    if not await core.has_permission(session, actor, project_id, permission):
        raise PermissionDeniedError(denial_message or _("You no longer have permission to change this conversation"))
    await core.require_write(session, actor, project_id, permission)


async def recheck_under_lock(
    session: AsyncSession, actor: User, permission: str, conversation: Conversation
) -> Conversation:
    """Lock the conversation and check again, from fresh rows, that *actor* and an agent's person may write to it.

    Chat edits that use viewer access call this before changing a conversation:
    removal, an access change or a delete since the route found it returns 404.
    The account is checked again for its authentication channel and loss of the
    write permission returns 403. Writes that name users lock them first
    (``People.lock_users``): a user's delete takes its row before the chat's row.
    """
    locked = await lock(session, conversation)
    core = ports.access()
    actor = await core.refresh_write_actor(session, actor)
    await _require_opens(session, actor, permission, locked)
    await _require_write_permission(session, actor, permission, locked.project_id)
    return locked


async def require_owner(session: AsyncSession, actor: User, permission: str, conversation: Conversation) -> None:
    """Under the lock: *actor*, and an agent's person, are each an owner of *conversation* or an administrator (403).

    An administrator always passes, so a chat whose owners are gone stays
    manageable. When only the agent's person fails, the refusal is audited.
    """
    owners = set(
        await session.scalars(
            select(ConversationMember.user_id).where(
                ConversationMember.conversation_id == conversation.id, ConversationMember.role == ROLE_OWNER
            )
        )
    )
    grants = await ports.access().grants(session, actor, conversation.kind)
    mine, *others = [grant.admin or grant.user_id in owners for grant in grants]
    if not mine:
        raise PermissionDeniedError(
            _("Only an owner of the conversation or an administrator may change its owners or its access")
        )
    if not all(others):
        await refuse_for_person(session, actor, permission, conversation.project_id)


async def person_opens(session: AsyncSession, actor: User, permission: str, conversation: Conversation) -> None:
    """After a write: refuse (403, audited) when an agent would leave its person unable to open the conversation.

    A no-op for anyone else. The refusal raises, so the request's transaction is rolled back.
    """
    if acts_for_person(actor) is not None and not await is_visible(session, conversation, actor):
        await refuse_for_person(session, actor, permission, conversation.project_id)


async def refuse_for_person(session: AsyncSession, actor: User, permission: str, project_id: int) -> None:
    """Record that *actor*'s person stopped the write, and raise the 403 for it."""
    access = ports.access()
    await access.audit_person_refusal(session, actor, project_id, permission)
    raise access.person_refusal()


async def audit_hidden_write(
    session: AsyncSession, actor: User, permission: str, project_id: int, kind: str, number: int
) -> None:
    """Record a write to a conversation that only the person *actor* acts for may not open.

    Called on the 404 of a write, which stays a 404. The row names the actor,
    its key, the person, the project and *permission*, never the
    conversation. Nothing is written for anyone else, nor when the agent
    could not make the write by its own rights either. Both checks run
    whatever the first finds, so a hidden conversation and a missing one take
    the same queries, and in a request the row is written after the response.
    """
    if acts_for_person(actor) is None:
        return
    own = await _clause(session, actor, (kind,), own_rights=True)
    opens = await session.scalar(
        select(Conversation.id).where(
            Conversation.project_id == project_id, Conversation.kind == kind, Conversation.number == number, own
        )
    )
    permitted = await ports.access().has_permission(session, actor, project_id, permission)
    if opens is not None and permitted:
        await ports.access().audit_person_refusal(session, actor, project_id, permission)
