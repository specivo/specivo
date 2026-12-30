"""The decision log: record, read, change, delete and list a project's decisions.

Behaviour (wiki "Knowledge Meetings and Scheduling - Graph Improvements",
heading "8. Decision log"):

- **Numbering**: ``projects.decision_sequence`` is incremented with
  ``UPDATE ... RETURNING`` in the creating transaction, so two creates at once
  queue on the project row and get two numbers; a deleted decision's number
  is never handed out again.
- **Access**: ``decision_access`` (read: ``view_issues`` or ``view_wiki``;
  write: ``manage_decisions`` plus the "on behalf of" guard over every item
  the write names). A hidden project is the same 404 as a missing one.
- **Provenance**: a decision and each link record who made them, through
  which key, and for whom (``provenance.stamp`` reads the acting principal).
- **Optimistic lock**: an update with a stale ``lock_version`` is 409
  ``conflict_lock_version``.
- **Hidden source**: an update that sends ``source`` (to replace or clear
  it) is 403 on ``source`` when the writer, or the person an agent acts for,
  may not open the current source; the refusal never names it. An update
  that leaves ``source`` out keeps it (``decision_access.require_source_readable``).
- **Hidden deciders**: an update's ``deciders`` replace only the deciders
  the writer (and the person an agent acts for) may see in the user
  directory; the hidden ones stay where they were (``_replace_deciders``).
- **Supersede and links**: ``decision_supersede`` (both rows in one
  transaction, cycles refused) and ``decision_links``.
- **Delete**: the row goes with its deciders and links. A decision it had
  superseded keeps status ``superseded`` with ``superseded_by`` empty: nothing
  is reopened silently.
- **Quote copies**: a decision whose source is an excerpt of a meeting (at
  create, or an update that gives it a new one) is recorded as an
  ``unknown`` quote copy (``quote_copies.record_decision``): a redaction of
  the meeting lists it. The record goes with the decision.
- **Audit**: ``DECISION_CREATED`` / ``UPDATED`` / ``SUPERSEDED`` / ``DELETED``
  with the number, the changed field names, the channel (``source``: ``api``,
  ``mcp`` or ``web``) and, through a key, the person acted for; never text.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime as SqlDateTime
from sqlalchemy import Select, cast, exists, func, or_, select, true, update

from specivo.core.exceptions import ConflictError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import recipient_timezone
from specivo.core.time_window import TimeWindow
from specivo.models.decision import (
    STATUS_ACCEPTED,
    STATUS_PROPOSED,
    STATUS_SUPERSEDED,
    Decision,
    DecisionDecider,
    DecisionLink,
)
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.decision import MAX_DECIDERS
from specivo.services import decision_access, private_note_access, provenance, quote_copies
from specivo.services.decision_items import NO_SOURCE, Source, materialize, resolve_source
from specivo.services.entity_link_people import shows_people
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE
from specivo.services.meeting_service import principal_details
from specivo.services.nameable_users import viewers_users_clause
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.schemas.decision import DeciderIn, DecisionCreate, DecisionUpdate
    from specivo.services.entity_link_model import NodeKey

_audit = SecurityAuditService()

#: The channels a write is audited with.
CHANNEL_API = "api"
CHANNEL_MCP = "mcp"
CHANNEL_WEB = "web"

#: ``status=current`` in a list: decisions still in force or under discussion.
CURRENT_STATUSES: tuple[str, ...] = (STATUS_PROPOSED, STATUS_ACCEPTED)
#: The fields an update may change, in the order the audit row names them.
UPDATABLE: tuple[str, ...] = (
    "title",
    "statement",
    "rationale",
    "status",
    "decided_on",
    "needs_implementation",
)
#: The most decisions ``for_item`` returns.
FOR_ITEM_MAX = 200


@dataclass(frozen=True, slots=True)
class DecisionFilters:
    """The filters of a decision list."""

    statuses: tuple[str, ...] = ()
    window: TimeWindow = field(default_factory=TimeWindow)
    decider: str | None = None
    #: Text in the title, statement or rationale; a number ("12", "#12") also matches that decision, listed first.
    q: str | None = None
    # An issue (ACME-12) or page (wiki:ACME/slug): only the decisions tied to it (``for_item``).
    item: str | None = None
    #: Leave out the decision with this number (a picker on that decision's own page).
    exclude_number: int | None = None

    @property
    def number(self) -> int | None:
        """The decision number *q* names ("12" or "#12"), or None."""
        return decision_number(self.q or "")


def decision_number(raw: str) -> int | None:
    """The decision number *raw* is ("12" or "#12", at most nine digits, not 0), or None."""
    raw = raw.strip().removeprefix("#")
    number = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 9 else 0
    return number or None


def statuses_of(values: Iterable[str] | None) -> tuple[str, ...]:
    """The statuses a ``status`` filter names (``current`` is proposed and accepted), in a stable order."""
    wanted: list[str] = []
    for value in values or ():
        for status_value in CURRENT_STATUSES if value == "current" else (value,):
            if status_value not in wanted:
                wanted.append(status_value)
    return tuple(wanted)


async def log(
    session: AsyncSession,
    event: AuditEvent,
    decision: Decision,
    actor: User,
    channel: str,
    **details: Any,
) -> None:
    """Audit *event* on *decision* (see the module docstring); *details* are ids, numbers and field names only."""
    data: dict[str, Any] = {"number": decision.number, "source": channel, **details}
    data.update(principal_details(actor))
    await _audit.log_event(
        session,
        event,
        user_id=actor.id,
        resource_type="decision",
        resource_id=decision.id,
        project_id=decision.project_id,
        details=data,
    )


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class DecisionService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def get(self, session: AsyncSession, project: Project, number: int) -> Decision:
        """Decision *number* of *project* (the caller checked the reader); 404 when there is none."""
        decision = await session.scalar(
            select(Decision).where(Decision.project_id == project.id, Decision.number == number)
        )
        if decision is None:
            raise decision_access.decision_not_found()
        return decision

    async def page(
        self,
        session: AsyncSession,
        reader: User,
        project: Project,
        filters: DecisionFilters,
        *,
        offset: int = 0,
        limit: int = 25,
    ) -> tuple[list[Decision], int]:
        """A page of *project*'s decisions, newest number first, and the total; the caller checked the reader.

        An ``item`` the reader may not open matches nothing, like one that does not exist.
        """
        stmt = self._filtered(select(Decision).where(Decision.project_id == project.id), reader, filters)
        if filters.decider:
            stmt = stmt.where(await _decider_clause(session, reader, filters.decider))
        if filters.item:
            node = await _visible_item_or_none(session, reader, filters.item)
            if node is None:
                return [], 0
            stmt = stmt.where(await tied_clause(session, reader, node))
        total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        order: list[ColumnElement[Any]] = [Decision.number.desc()]
        if filters.number is not None:
            order.insert(0, (Decision.number != filters.number).asc())
        rows = await session.execute(stmt.order_by(*order).offset(offset).limit(limit))
        return list(rows.scalars()), total

    def _filtered(self, stmt: Select[Any], reader: User, filters: DecisionFilters) -> Select[Any]:
        if filters.statuses:
            stmt = stmt.where(Decision.status.in_(filters.statuses))
        if filters.window.active:
            zone = getattr(recipient_timezone(reader.timezone), "key", "UTC")
            decided = func.timezone(zone, cast(Decision.decided_on, SqlDateTime()))
            stmt = stmt.where(filters.window.clause(func.coalesce(decided, Decision.created_at)))
        if filters.q:
            needle = f"%{_escape_like(filters.q.strip())}%"
            matches: list[ColumnElement[bool]] = [
                Decision.title.ilike(needle, escape="\\"),
                Decision.statement.ilike(needle, escape="\\"),
                Decision.rationale.ilike(needle, escape="\\"),
            ]
            if filters.number is not None:
                matches.append(Decision.number == filters.number)
            stmt = stmt.where(or_(*matches))
        if filters.exclude_number is not None:
            stmt = stmt.where(Decision.number != filters.exclude_number)
        return stmt

    async def for_item(
        self, session: AsyncSession, reader: User, item: NodeKey, *, project_id: int | None = None
    ) -> list[Decision]:
        """The decisions tied to issue or page *item* (``tied_clause``) that *reader* may read.

        *item* is one the reader may see (the caller resolved it). With
        *project_id*, only that project's decisions. The newest
        ``FOR_ITEM_MAX``, by number, after every visibility filter.
        """
        tied = await tied_clause(session, reader, item)
        stmt = select(Decision).where(tied)
        if project_id is not None:
            stmt = stmt.where(Decision.project_id == project_id)
        project_ids = set((await session.execute(stmt.with_only_columns(Decision.project_id).distinct())).scalars())
        if not project_ids:
            return []
        projects = (await session.execute(select(Project).where(Project.id.in_(project_ids)))).scalars()
        readable = await decision_access.readable_project_ids(session, reader, list(projects))
        rows = await session.execute(
            stmt.where(Decision.project_id.in_(readable))
            .order_by(Decision.number.desc(), Decision.project_id)
            .limit(FOR_ITEM_MAX)
        )
        return list(rows.scalars())

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def create(
        self,
        session: AsyncSession,
        project: Project,
        data: DecisionCreate,
        actor: User,
        *,
        channel: str = CHANNEL_API,
        source: Source | None = None,
    ) -> Decision:
        """Record a decision numbered next in *project*; see the module docstring.

        *source*: a source the caller resolved and checked already (a passage marked as a decision), used
        instead of ``data.source``.
        """
        await decision_access.require_manage(session, actor, project)
        if source is None:
            source = await resolve_source(session, actor, data.source) if data.source else NO_SOURCE
        await decision_access.require_manage(session, actor, project, _items(source))
        # A passage named by ref becomes an excerpt now, under the transcript's lock.
        source = await materialize(session, source, actor)
        users = await self._decider_users(session, actor, data.deciders)
        number = int(
            await session.scalar(
                update(Project)
                .where(Project.id == project.id)
                .values(decision_sequence=Project.decision_sequence + 1)
                .returning(Project.decision_sequence)
            )
            or 0
        )
        decision = Decision(
            project_id=project.id,
            number=number,
            title=data.title,
            statement=data.statement,
            rationale=data.rationale or None,
            status=data.status,
            decided_on=data.decided_on,
            needs_implementation=data.needs_implementation,
            author_id=actor.id,
            **source.columns(),
            **provenance.stamp(actor).columns(),
        )
        session.add(decision)
        await session.flush()
        # A source excerpt: the title and statement may hold the meeting's words (the transcript's lock is held).
        await quote_copies.record_decision(session, decision)
        await self._replace_deciders(session, decision, data.deciders, users, actor)
        await log(session, AuditEvent.DECISION_CREATED, decision, actor, channel)
        return decision

    async def update(
        self,
        session: AsyncSession,
        project: Project,
        decision: Decision,
        data: DecisionUpdate,
        actor: User,
        *,
        channel: str = CHANNEL_API,
    ) -> Decision:
        """Apply the fields *data* sets; 409 for a stale ``lock_version``; see ``DecisionUpdate``."""
        await decision_access.require_manage(session, actor, project)
        if "source" in data.model_fields_set:
            await decision_access.require_source_readable(session, actor, decision)
        source = await _update_source(session, actor, data)
        await decision_access.require_manage(session, actor, project, _items(source) if source else ())
        if source is not None:
            # Before the decision's row lock: the transcript's lock comes first (excerpt hooks update decisions).
            source = await materialize(session, source, actor, decision.source_excerpt_id)
        await session.refresh(decision, with_for_update=True)
        if data.lock_version != decision.lock_version:
            raise ConflictError(_("The decision was changed by someone else; reload it and try again"))
        excerpt_before = decision.source_excerpt_id
        changed = _apply_fields(decision, data, source)
        if decision.source_excerpt_id is not None and decision.source_excerpt_id != excerpt_before:
            # A new source excerpt (made by materialize, under the transcript's lock): record it like a create.
            await quote_copies.record_decision(session, decision)
        if data.deciders is not None:
            users = await self._decider_users(session, actor, data.deciders)
            if await self._replace_deciders(session, decision, data.deciders, users, actor):
                changed.append("deciders")
        if not changed:
            return decision
        decision.updated_at = func.now()
        await session.flush()
        await session.refresh(decision)
        await log(session, AuditEvent.DECISION_UPDATED, decision, actor, channel, changed=changed)
        return decision

    async def delete(
        self, session: AsyncSession, project: Project, decision: Decision, actor: User, *, channel: str = CHANNEL_API
    ) -> None:
        """Delete *decision* with its deciders and links; what it superseded stays superseded."""
        await decision_access.require_manage(session, actor, project)
        await log(session, AuditEvent.DECISION_DELETED, decision, actor, channel)
        await session.delete(decision)
        await session.flush()

    # ------------------------------------------------------------------
    # Deciders
    # ------------------------------------------------------------------

    @staticmethod
    async def _decider_users(session: AsyncSession, actor: User, deciders: list[DeciderIn] | None) -> dict[str, int]:
        """The user id of each login among *deciders*, among the users *actor* may see; 422 for any other.

        An agent acting for a person names only users the person may see too
        (a user hidden from either answers like an unknown login).
        """
        logins = {d.login.lower() for d in deciders or () if d.login}
        if not logins:
            return {}
        stmt = select(func.lower(User.login), User.id).where(
            func.lower(User.login).in_(logins), User.is_service_account.is_(False)
        )
        clause = await viewers_users_clause(session, actor)
        if clause is not None:
            stmt = stmt.where(clause)
        found: dict[str, int] = {login: user_id for login, user_id in await session.execute(stmt)}
        missing = sorted(logins - found.keys())
        if missing:
            raise ValidationError(_("Unknown user: %(login)s") % {"login": missing[0]}, field="deciders")
        return found

    @staticmethod
    async def _replace_deciders(
        session: AsyncSession,
        decision: Decision,
        deciders: list[DeciderIn] | None,
        users: dict[str, int],
        actor: User,
    ) -> bool:
        """Store *deciders* in order (duplicates dropped), keeping the stored ones *actor* may not see.

        *actor* (and the person an agent acts for) can neither see nor name a
        user the directory hides from them, so the list they send replaces
        only the deciders they can see: each hidden decider stays in its
        place. Whether the list changed (so an unchanged visible part records
        no change). Called under the decision's row lock.
        """
        stored = await _stored_deciders(session, decision, actor)
        merged = _keep_hidden(stored, _entries(deciders, users))
        if [(row.user_id, row.name) for row, _hidden in stored] == merged:
            return False
        if len(merged) > MAX_DECIDERS:
            raise ValidationError(
                _("Name at most %(count)s deciders, counting the people you cannot see.") % {"count": MAX_DECIDERS},
                field="deciders",
            )
        for row, _hidden in stored:
            await session.delete(row)
        await session.flush()
        for position, (user_id, name) in enumerate(merged):
            session.add(DecisionDecider(decision_id=decision.id, user_id=user_id, name=name, position=position))
        await session.flush()
        return True


#: A decider as stored: ``(user_id, None)`` or ``(None, name)``.
type _Entry = tuple[int | None, str | None]


async def _stored_deciders(
    session: AsyncSession, decision: Decision, actor: User
) -> list[tuple[DecisionDecider, bool]]:
    """The stored deciders of *decision* in order, each with whether *actor* (or their person) may not see it."""
    clause = await viewers_users_clause(session, actor)
    seen = clause if clause is not None else true()
    rows = await session.execute(
        select(DecisionDecider, seen)
        .outerjoin(User, User.id == DecisionDecider.user_id)
        .where(DecisionDecider.decision_id == decision.id)
        .order_by(DecisionDecider.position, DecisionDecider.id)
    )
    return [(row, row.user_id is not None and not visible) for row, visible in rows]


def _entries(deciders: list[DeciderIn] | None, users: dict[str, int]) -> list[_Entry]:
    """*deciders* as stored entries, in order, each person or name once."""
    wanted: list[_Entry] = []
    for decider in deciders or ():
        entry = (users[decider.login.lower()], None) if decider.login else (None, decider.name)
        if not any(_same(entry, other) for other in wanted):
            wanted.append(entry)
    return wanted


def _keep_hidden(stored: list[tuple[DecisionDecider, bool]], wanted: list[_Entry]) -> list[_Entry]:
    """*wanted* in the places of the visible stored deciders, the hidden ones where they were; the rest at the end."""
    kept = {row.user_id for row, hidden in stored if hidden}
    # A user hidden since the names were checked is kept once, not named twice.
    pending = iter([entry for entry in wanted if entry[0] is None or entry[0] not in kept])
    merged: list[_Entry] = []
    for row, hidden in stored:
        if hidden:
            merged.append((row.user_id, row.name))
        elif (entry := next(pending, None)) is not None:
            merged.append(entry)
    merged.extend(pending)
    return merged


async def _decider_clause(session: AsyncSession, reader: User, decider: str) -> Any:
    """Decisions with a decider of that login or that name (any case).

    A user decider counts only when *reader*, and the person an agent acts
    for, may see that user (``viewers_users_clause``), so a hidden user's
    login matches what an unknown login does: nothing. A reader shown no
    names (anonymous) matches nothing at all.
    """
    if not shows_people(reader):
        return Decision.id.is_(None)
    wanted = decider.strip().lower()
    by_user = select(DecisionDecider.id).join(User, User.id == DecisionDecider.user_id)
    visible = await viewers_users_clause(session, reader)
    if visible is not None:
        by_user = by_user.where(visible)
    return or_(
        exists(by_user.where(DecisionDecider.decision_id == Decision.id, func.lower(User.login) == wanted)),
        exists(
            select(DecisionDecider.id).where(
                DecisionDecider.decision_id == Decision.id, func.lower(DecisionDecider.name) == wanted
            )
        ),
    )


async def _issue_project_id(session: AsyncSession, issue_id: int) -> int | None:
    """The project of an issue, without a query when the session holds the issue (as on the issue page)."""
    from specivo.models.issue import Issue

    loaded: Issue | None = session.identity_map.get(session.identity_key(Issue, issue_id))
    # An expired attribute is not in the instance's dict: reading it here would load it outside await.
    if loaded is not None and "project_id" in loaded.__dict__:
        return loaded.project_id
    return await session.scalar(select(Issue.project_id).where(Issue.id == issue_id))


async def tied_clause(session: AsyncSession, reader: User, item: NodeKey) -> Any:
    """Decisions tied to issue or page *item* as *reader* may see the tie.

    Decided on *item* itself, linked to it, or decided in one of its comments
    that *reader* may read (not private, their own, or ``view_private_notes``
    in the comment's project): a decision taken in a private comment the
    reader may not read is not listed under the issue. *item* is one the
    reader may see, so the source or link that ties a decision to it is
    visible too. Any other item type ties nothing.
    """
    from specivo.models.wiki import Wiki, WikiPage

    node_type, node_id = item
    if node_type == ISSUE:
        parent, direct = Journal.issue_id == node_id, Decision.source_issue_id == node_id
        linked = DecisionLink.target_issue_id == node_id
        project_id = await _issue_project_id(session, node_id)
    elif node_type == WIKI_PAGE:
        parent, direct = Journal.wiki_page_id == node_id, Decision.source_wiki_page_id == node_id
        linked = DecisionLink.target_wiki_page_id == node_id
        project_id = await session.scalar(
            select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.id == node_id)
        )
    else:
        return Decision.id.is_(None)
    grant = private_note_access.NoteGrant.HIDDEN
    if project_id is not None:
        grant = await private_note_access.project_grant(session, reader, project_id)
    journals = select(Journal.id).where(parent, Journal.notes.is_not(None), grant.clause(reader.id))
    return or_(
        direct,
        Decision.source_journal_id.in_(journals),
        exists(select(DecisionLink.id).where(DecisionLink.decision_id == Decision.id, linked)),
    )


async def _visible_item_or_none(session: AsyncSession, reader: User, ref: str) -> NodeKey | None:
    """The issue or page *ref* names if *reader* may open it, else None (missing, hidden or not an item alike)."""
    from specivo.core.exceptions import AppError
    from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, resolve_item_ref

    try:
        node = await resolve_item_ref(session, reader, ref)
    except AppError as exc:
        if exc.status_code in (401, 403, 404):
            return None
        raise
    return node if node[0] in (ISSUE, WIKI_PAGE) else None


async def _update_source(session: AsyncSession, actor: User, data: DecisionUpdate) -> Source | None:
    """The source an update sets (``NO_SOURCE`` to clear it), or None when it leaves the source alone."""
    if "source" not in data.model_fields_set:
        return None
    return await resolve_source(session, actor, data.source) if data.source else NO_SOURCE


def _apply_fields(decision: Decision, data: DecisionUpdate, source: Source | None) -> list[str]:
    """Set the plain fields and the source *data* changes on *decision*; the names of those that changed."""
    sent = data.model_fields_set
    changed = [name for name in UPDATABLE if name in sent and getattr(decision, name) != getattr(data, name)]
    for name in changed:
        setattr(decision, name, getattr(data, name))
    if "status" in changed and decision.status != STATUS_SUPERSEDED:
        decision.superseded_by_id = None
    if source is not None and source.columns() != _source_columns(decision):
        for column, value in source.columns().items():
            setattr(decision, column, value)
        changed.append("source")
    return changed


def _same(a: _Entry, b: _Entry) -> bool:
    if a[0] is not None:
        return a[0] == b[0]
    return b[1] is not None and (a[1] or "").lower() == b[1].lower()


def _items(source: Source) -> list[Any]:
    return [source.item] if source.item is not None else []


def _source_columns(decision: Decision) -> dict[str, Any]:
    return {
        "source_issue_id": decision.source_issue_id,
        "source_journal_id": decision.source_journal_id,
        "source_wiki_page_id": decision.source_wiki_page_id,
        "source_meeting_id": decision.source_meeting_id,
        "source_excerpt_id": decision.source_excerpt_id,
    }
