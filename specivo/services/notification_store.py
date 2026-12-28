"""The state of notification rows: listing, counting, read, unread, done, undone, retention.

Writing rows from events is not here (that is the notification writer, behind
``domain_events.write_notifications``); rendering a row is in
:mod:`specivo.services.notification_render`.

Every read and write is limited to the user's own rows and, for a
project-limited API key, to the rows of its projects (:func:`inbox_clause`);
rows without a project are outside such a key. The rows about a meeting the
reader may not open now are left out too (for an agent acting for a person,
one that person may not open), and for an administrator agent whose admin
rights are held back (its person is not an administrator) the rows about
issues it cannot see (:func:`reader_inbox_clause`), from pages, counts and
state changes alike.

**Paging** is by cursor over ``(last_event_at, id)``, newest first, never by
offset: the list changes while it is read. A row inserted between two page
requests is newer than the cursor and so never appears on a later page, and
no row is skipped. (A row whose ``last_event_at`` moves forward because an
event merged into it jumps above the cursor; the client learns about it from
the live event and refetches the top.)

**Merge on mark unread.** At most one unread, not done row exists per user and
group key (the unique partial index ``uq_notifications_unread_group``). When a
row becomes unread again (mark unread, or undone of a row that was unread
when it was marked done) and another unread row with its group key exists,
the two are merged into the newer one (:func:`_fold`) and the older is
deleted.

Every change queues ``notification.changed`` on the user's topic, sent after
commit (:func:`specivo.realtime.publisher.publish`).
"""

from __future__ import annotations

import base64
import binascii
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast, get_args

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Delete,
    Text,
    and_,
    any_,
    bindparam,
    delete,
    exists,
    false,
    func,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.sql_ids import id_in, id_not_in
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.notification import KINDS, MAX_ACTORS, MAX_EVENTS, REQUEST_KEYS, Notification, merge_data
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import LiveEvent, user_topic
from specivo.realtime.publisher import publish
from specivo.schemas.notification import MAX_NOTIFICATION_ID
from specivo.services import acting_principal
from specivo.services.api_key_scope import scope_clause

logger = logging.getLogger(__name__)

State = Literal["inbox", "unread", "done", "all"]
STATES: tuple[str, ...] = get_args(State)
Action = Literal["read", "unread", "done", "undone"]
ACTIONS: tuple[str, ...] = get_args(Action)

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
#: A cursor's timestamp must fall in these years (UTC); a real row's always does.
_MIN_CURSOR_YEAR = 2
_MAX_CURSOR_YEAR = 9998

#: Retention deletes this many rows per statement, each batch committed on its own.
PURGE_BATCH = 1000
#: And at most this many batches per run; a larger backlog is worked off over several days.
PURGE_MAX_BATCHES = 100


def inbox_clause(user_id: int) -> ColumnElement[bool]:
    """Select *user_id*'s notifications the current call may read or change.

    A project-limited API key reads only the notifications of its projects
    (``specivo.services.api_key_scope``); project-less ones are outside it.
    For a row about an issue the issue's *current* project must be inside the
    limit too, so a row is never reachable through a stale ``project_id``
    (``IssueService.move`` also re-syncs the column).
    """
    own: ColumnElement[bool] = Notification.user_id == user_id
    limit = scope_clause(Notification.project_id)
    if limit is None:
        return own
    # The same limit, on the issue's current project.
    issue_limit = cast("ColumnElement[bool]", scope_clause(Issue.project_id))
    issue_in_scope = or_(
        Notification.issue_id.is_(None),
        exists(select(Issue.id).where(Issue.id == Notification.issue_id, issue_limit)),
    )
    return and_(own, limit, issue_in_scope)


async def reader_inbox_clause(session: AsyncSession, user_id: int) -> ColumnElement[bool]:
    """:func:`inbox_clause`, narrowed to the rows about meetings and chats the reader may open now.

    A row about a meeting is written for its readers, but a reader may lose
    the meeting later: taken out of it, out of the project, or a role taken
    away. Such rows are left out of every page, count and state change, so
    the inbox reads as if the meeting had been deleted (which deletes its
    rows): a restricted meeting cannot be told from a missing one, nor its
    activity counted. A service account working for a person may take part in
    a meeting that person may not open; the same rule, applied with its person
    (``meeting_visibility.visible_meetings_clause``, rule 5), leaves those out
    too, so it learns neither that it takes part nor how active the meeting
    is. An administrator agent whose rights are held back also loses the rows
    about issues it cannot see (:func:`_agent_rows`).

    The narrowing is built once per session and principal (kept in
    ``session.info``), so a list with its counts, or a change with the new
    unread count, pays for the meetings rule once. The chats are in another
    schema, which no join reaches: their ids are read first, each time
    (:func:`_visible_chat_rows`).
    """
    clause = inbox_clause(user_id)
    principal = acting_principal.principal_for(user_id)
    cache: dict[tuple[int, acting_principal.ActingPrincipal | None], ColumnElement[bool]]
    cache = session.info.setdefault("notification_reader_rows_clause", {})
    narrowed = cache.get((user_id, principal))
    if narrowed is None:
        narrowed = await _reader_rows(session, user_id, principal)
        cache[(user_id, principal)] = narrowed
    return and_(clause, narrowed, await _visible_chat_rows(session, user_id))


async def _visible_chat_rows(session: AsyncSession, user_id: int) -> ColumnElement[bool]:
    """Rows about no chat, or about one the reader may open by the conversations read rule (rule 5 included)."""
    named = await session.scalars(
        select(Notification.conversation_id)
        .where(Notification.user_id == user_id, Notification.conversation_id.is_not(None))
        .distinct()
    )
    about_none = Notification.conversation_id.is_(None)
    opened = await _openable_chats(session, user_id, {i for i in named if i is not None})
    return or_(about_none, id_in(Notification.conversation_id, opened)) if opened else about_none


async def _openable_chats(session: AsyncSession, user_id: int, conversation_ids: set[int]) -> set[int]:
    """The chats among *conversation_ids* the reader may open now (no query when there are none)."""
    if not conversation_ids:
        return set()
    from specivo.conversations import api as conversations

    reader = await session.get(User, user_id)
    return set() if reader is None else await conversations.visible_conversation_ids(session, reader, conversation_ids)


async def _reader_rows(
    session: AsyncSession, user_id: int, principal: acting_principal.ActingPrincipal | None
) -> ColumnElement[bool]:
    """The rows *user_id* may read: about no meeting or one they may open; an agent's, :func:`_agent_rows`."""
    if principal is not None and principal.acts_for_someone_else:
        return await _agent_rows(session, user_id)
    reader = await session.get(User, user_id)
    if reader is None:
        return false()
    return await _visible_meeting_rows(session, reader)


async def _agent_rows(session: AsyncSession, user_id: int) -> ColumnElement[bool]:
    """The rows an agent acting for a person may read: meetings both may open, and for a held-back admin, issues.

    An administrator agent whose person is not an administrator
    (``acting_principal.admin_held_back``) sees issues by its own roles. The
    writer gives it no rows about other issues (the stored-account rule), but
    rows written earlier, or before its person was demoted, stay; they are
    left out here as well, so its pages and its unread and per-kind and
    per-project counts never show activity on issues it cannot open, nor a
    private note it may not read (:func:`_readable_note_rows`).
    """
    reader = await session.get(User, user_id)
    if reader is None:
        return false()
    meetings = await _visible_meeting_rows(session, reader)
    if acting_principal.admin_held_back(reader) is None:
        return meetings
    return and_(meetings, await _visible_issue_rows(session, reader), await _readable_note_rows(session, reader))


def _by_agent(user_id: int) -> bool:
    """Whether *user_id* reads now as an agent acting for a person (rule 5: narrowed in SQL, always)."""
    principal = acting_principal.principal_for(user_id)
    return principal is not None and principal.acts_for_someone_else


async def _openable(session: AsyncSession, user_id: int, meeting_ids: set[int]) -> set[int]:
    """The meetings among *meeting_ids* the reader may open now (no query when there are none)."""
    if not meeting_ids:
        return set()
    from specivo.services.meeting_visibility import visible_ids

    reader = await session.get(User, user_id)
    return set() if reader is None else await visible_ids(session, reader, meeting_ids)


async def _visible_meeting_rows(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """Rows about no meeting, or about one *reader* may open by the meetings read rule."""
    from specivo.services.meeting_visibility import visible_meetings_clause

    visible = select(Meeting.id).where(await visible_meetings_clause(session, reader))
    return or_(Notification.meeting_id.is_(None), Notification.meeting_id.in_(visible))


async def _readable_note_rows(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """Rows whose latest history entry is not a private note *reader* may not read (nor wrote).

    The private note rule of rendering (``view_private_notes`` in the
    project), checked once for the projects of *reader*'s rows that point at
    somebody else's private note: two queries, then a correlated ``NOT EXISTS``.
    """
    from specivo.models.journal import Journal
    from specivo.models.project import Project
    from specivo.services.permission_service import Permission, projects_granting

    others_private = and_(Journal.is_private, Journal.user_id != reader.id)
    project_ids = (
        await session.execute(
            select(Journal.project_id)
            .join(Notification, Notification.journal_id == Journal.id)
            .where(Notification.user_id == reader.id, others_private)
            .distinct()
        )
    ).scalars()
    projects = (await session.execute(select(Project).where(id_in(Project.id, list(project_ids))))).scalars()
    allowed = await projects_granting(session, reader, list(projects), Permission.VIEW_PRIVATE_NOTES)
    unreadable = select(Journal.id).where(
        Journal.id == Notification.journal_id, others_private, id_not_in(Journal.project_id, sorted(allowed))
    )
    return ~exists(unreadable)


async def _visible_issue_rows(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """Rows about no issue, or about one *reader* may see now (``IssueService.visible_issues_clause``)."""
    from specivo.services.issue_service import IssueService

    clause = await IssueService().visible_issues_clause(session, reader)
    if clause is None:  # an administrator: never the case for a held-back agent, kept as a safe default
        return true()
    visible = select(Issue.id).where(clause)
    return or_(Notification.issue_id.is_(None), Notification.issue_id.in_(visible))


#: ``ON CONFLICT DO UPDATE`` value of ``data`` when an event merges into the unread row of its group:
#: the incoming ``events`` appended (oldest first, the newest :data:`MAX_EVENTS` kept) and the
#: incoming ``actor_ids`` put first (distinct, :data:`MAX_ACTORS` kept), and the ids both rows have
#: under :data:`REQUEST_KEYS`, as ``merge_data`` does.
UPSERT_MERGED_DATA = text(
    "notifications.data || jsonb_build_object("
    "'events', (SELECT coalesce(jsonb_agg(e ORDER BY ord), '[]'::jsonb) FROM ("
    "SELECT e, ord FROM jsonb_array_elements("
    "coalesce(notifications.data->'events', '[]'::jsonb) || coalesce(excluded.data->'events', '[]'::jsonb)"
    ") WITH ORDINALITY AS t(e, ord) ORDER BY ord DESC LIMIT :max_events) AS newest), "
    "'actor_ids', (SELECT coalesce(jsonb_agg(a ORDER BY first_seen), '[]'::jsonb) FROM ("
    "SELECT a, min(ord) AS first_seen FROM jsonb_array_elements("
    "coalesce(excluded.data->'actor_ids', '[]'::jsonb) || coalesce(notifications.data->'actor_ids', '[]'::jsonb)"
    ") WITH ORDINALITY AS t(a, ord) WHERE a <> 'null'::jsonb GROUP BY a ORDER BY first_seen LIMIT :max_actors"
    ") AS distinct_actors))"
    " || (SELECT coalesce(jsonb_object_agg(key, ids), '{}'::jsonb) FROM unnest(:request_keys) AS k(key), LATERAL ("
    "SELECT jsonb_agg(DISTINCT r ORDER BY r) AS ids FROM jsonb_array_elements("
    "coalesce(notifications.data->key, '[]'::jsonb) || (excluded.data->key)) AS t(r)"
    ") AS both_rows WHERE jsonb_exists(excluded.data, key))"
).bindparams(
    bindparam("request_keys", list(REQUEST_KEYS), type_=ARRAY(Text)), max_events=MAX_EVENTS, max_actors=MAX_ACTORS
)


def _group_lock_name(user_id: int, key: str) -> str:
    return f"notification-group:{int(user_id)}:{key}"


#: Locks the names in ``:names`` one after the other, in array order, in one statement.
_LOCK_NAMES = text(
    "SELECT count(pg_advisory_xact_lock(hashtextextended(t.name, 0)))"
    " FROM unnest(:names) WITH ORDINALITY AS t(name, ord)"
).bindparams(bindparam("names", type_=ARRAY(Text)))


async def lock_groups(session: AsyncSession, user_id: int, keys: Iterable[str]) -> None:
    """Take transaction-scoped advisory locks on the user's notification groups, in a fixed order.

    Every path that can make a row of a group unread (writing an event, mark
    unread, undone) takes the lock first, so they serialise per
    ``(user_id, group_key)`` and the unique unread index never fails between
    them. The locks are released at commit or rollback.
    """
    await lock_user_groups(session, ((user_id, key) for key in keys))


async def lock_user_groups(session: AsyncSession, groups: Iterable[tuple[int, str]]) -> None:
    """Lock the ``(user_id, group_key)`` pairs of *groups*, of any number of users, in one statement.

    The pairs are locked in one global order, sorted by ``(user_id, key)``,
    so two writers that each lock the groups of several users can never wait
    for each other in a cycle. :func:`lock_groups` is the one-user form and
    uses the same lock names.
    """
    names = [_group_lock_name(user_id, key) for user_id, key in sorted({(int(u), k) for u, k in groups})]
    if names:
        await session.execute(_LOCK_NAMES, {"names": names})


_UNREAD: ColumnElement[bool] = and_(Notification.read_at.is_(None), Notification.done_at.is_(None))

_STATE_CLAUSES: dict[str, ColumnElement[bool] | None] = {
    "inbox": Notification.done_at.is_(None),
    "unread": _UNREAD,
    "done": Notification.done_at.is_not(None),
    "all": None,
}


@dataclass(frozen=True, slots=True)
class NotificationFilter:
    """Which rows a list or a bulk change covers.

    ``kinds`` empty means every kind; ``project_ids`` None means every project
    (an empty tuple matches nothing); ``issue_id`` narrows to one issue.
    """

    state: State = "inbox"
    kinds: tuple[str, ...] = ()
    project_ids: tuple[int, ...] | None = None
    issue_id: int | None = None

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValidationError(f"Unknown state {self.state!r}", field="state")
        unknown = [k for k in self.kinds if k not in KINDS]
        if unknown:
            raise ValidationError(f"Unknown kind {unknown[0]!r}", field="kind")

    def clauses(self) -> list[ColumnElement[bool]]:
        out: list[ColumnElement[bool]] = []
        state = _STATE_CLAUSES[self.state]
        if state is not None:
            out.append(state)
        if self.kinds:
            out.append(Notification.kind.in_(self.kinds))
        if self.project_ids is not None:
            out.append(Notification.project_id.in_(self.project_ids))
        if self.issue_id is not None:
            out.append(Notification.issue_id == self.issue_id)
        return out


@dataclass(frozen=True, slots=True)
class Cursor:
    """A position in the inbox order: the last row of the previous page."""

    last_event_at: datetime
    id: int

    def encode(self) -> str:
        raw = f"{self.last_event_at.isoformat()}|{self.id}".encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def decode(cls, value: str) -> Cursor:
        """Parse a cursor from a client; anything this module did not produce is a 422 "Invalid cursor".

        The cursor is client input: the id must fit the BIGINT column and the
        timestamp must be aware and representable in UTC (a date at the edge
        of the calendar with an offset would overflow when the driver
        converts it), so neither can reach the query as an error.
        """
        try:
            raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
            moment, _, row_id = raw.partition("|")
            parsed = datetime.fromisoformat(moment)
            if parsed.tzinfo is None:
                raise ValueError("naive timestamp")
            moment_utc = parsed.astimezone(UTC)
            if not _MIN_CURSOR_YEAR <= moment_utc.year <= _MAX_CURSOR_YEAR:
                raise ValueError("timestamp out of range")
            ident = int(row_id)
            if not 1 <= ident <= MAX_NOTIFICATION_ID:
                raise ValueError("id out of range")
            return cls(moment_utc, ident)
        except ValueError, OverflowError, UnicodeDecodeError, binascii.Error:
            raise ValidationError("Invalid cursor", field="cursor") from None

    @classmethod
    def after(cls, row: Notification) -> Cursor:
        return cls(row.last_event_at, row.id)


@dataclass(slots=True)
class Page:
    items: list[Notification]
    next_cursor: str | None


@dataclass(slots=True)
class Counts:
    """Unread rows: in total and per kind (every kind present, zero included)."""

    total: int
    by_kind: dict[str, int] = field(default_factory=dict)


def _limit(limit: int) -> int:
    if not 1 <= limit <= MAX_LIMIT:
        raise ValidationError(f"limit must be between 1 and {MAX_LIMIT}", field="limit")
    return limit


def _changed(session: AsyncSession, user_id: int, reason: str, ids: Sequence[int]) -> None:
    """Queue ``notification.changed`` for the user's other tabs; it carries one id when one row changed."""
    payload: dict[str, Any] = {"reason": reason if len(ids) == 1 else "bulk"}
    if len(ids) == 1:
        payload["notification_id"] = ids[0]
    publish(session, LiveEvent(type=MessageType.NOTIFICATION_CHANGED, topics=(user_topic(user_id),), payload=payload))


def _fold(target: Notification, others: Iterable[Notification]) -> None:
    """Merge *others* into *target*, the newest row of a group: counts add up, the latest event wins."""
    for other in others:
        target.event_count += other.event_count
        target.emailed_event_count += other.emailed_event_count
        target.data = merge_data(other.data, target.data)
        target.created_at = min(target.created_at, other.created_at)
        if other.email_due_at is not None and (target.email_due_at is None or other.email_due_at < target.email_due_at):
            target.email_due_at = other.email_due_at


class NotificationStore:
    """State operations on a user's notification rows. Stateless; every method takes the session."""

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def list_page(
        self,
        session: AsyncSession,
        user_id: int,
        filters: NotificationFilter | None = None,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> Page:
        """One page of rows, newest first; ``next_cursor`` is None on the last page."""
        limit = _limit(limit)
        inbox = await reader_inbox_clause(session, user_id)
        stmt = select(Notification).where(inbox, *(filters or NotificationFilter()).clauses())
        if cursor:
            after = Cursor.decode(cursor)
            stmt = stmt.where(tuple_(Notification.last_event_at, Notification.id) < (after.last_event_at, after.id))
        stmt = stmt.order_by(Notification.last_event_at.desc(), Notification.id.desc()).limit(limit + 1)
        rows = list((await session.execute(stmt)).scalars())
        more = len(rows) > limit
        rows = rows[:limit]
        return Page(rows, Cursor.after(rows[-1]).encode() if more else None)

    async def get(self, session: AsyncSession, user_id: int, notification_id: int) -> Notification | None:
        """One of the user's rows, or None for an id that is not theirs (or outside the key's limit)."""
        inbox = await reader_inbox_clause(session, user_id)
        stmt = select(Notification).where(Notification.id == notification_id, inbox)
        return (await session.execute(stmt)).scalar_one_or_none()

    async def unread_count(self, session: AsyncSession, user_id: int) -> int:
        """The unread rows (the header bell's badge, on every page): :meth:`counts`' total."""
        return (await self.counts(session, user_id)).total

    async def counts(self, session: AsyncSession, user_id: int, project_ids: tuple[int, ...] | None = None) -> Counts:
        """Unread rows in total and per kind; only of *project_ids* when given.

        One query, grouped by kind and subject, for a reader acting for themselves: the rules of meetings and
        chats (:func:`reader_inbox_clause`) are then applied to those found, so a reader with no unread row
        about one (the usual case, on every page's bell) pays nothing for them. An agent acting for a
        person counts with its narrowed clause.
        """
        about = (Notification.kind, Notification.meeting_id, Notification.conversation_id)
        stmt = select(*about, func.count()).where(_UNREAD)
        if project_ids is not None:
            stmt = stmt.where(Notification.project_id.in_(project_ids))
        by_agent = _by_agent(user_id)
        inbox = await reader_inbox_clause(session, user_id) if by_agent else inbox_clause(user_id)
        rows = (await session.execute(stmt.where(inbox).group_by(*about))).all()
        meetings = {meeting_id for _kind, meeting_id, _chat, _count in rows if meeting_id is not None}
        chats = {chat_id for _kind, _meeting, chat_id, _count in rows if chat_id is not None}
        if not by_agent:
            meetings = await _openable(session, user_id, meetings)
            chats = await _openable_chats(session, user_id, chats)
        by_kind = dict.fromkeys(KINDS, 0)
        for kind, meeting_id, chat_id, count in rows:
            if (meeting_id is None or meeting_id in meetings) and (chat_id is None or chat_id in chats):
                by_kind[kind] = by_kind.get(kind, 0) + int(count)
        return Counts(sum(by_kind.values()), by_kind)

    # ------------------------------------------------------------------
    # State changes
    # ------------------------------------------------------------------

    async def mark_read(self, session: AsyncSession, user_id: int, ids: Collection[int]) -> int:
        """Mark the user's unread rows among *ids* read; returns how many changed."""
        return await self._update(
            session, user_id, "read", [Notification.id.in_(list(ids)), _UNREAD], {"read_at": utcnow()}
        )

    async def mark_done(self, session: AsyncSession, user_id: int, ids: Collection[int]) -> int:
        """Mark the user's rows among *ids* done (and read); returns how many changed."""
        return await self._done(session, user_id, [Notification.id.in_(list(ids))])

    async def mark_unread(self, session: AsyncSession, user_id: int, ids: Collection[int]) -> dict[int, int]:
        """Clear ``read_at`` of the user's read, not done rows among *ids*.

        Returns ``{requested id: id of the unread row it is now part of}`` for
        every row that changed; the two differ when it was merged into another
        unread row of its group.
        """
        return await self._reactivate(
            session,
            user_id,
            [Notification.id.in_(list(ids)), Notification.read_at.is_not(None), Notification.done_at.is_(None)],
            reason="updated",
            clear_read=True,
        )

    async def mark_undone(self, session: AsyncSession, user_id: int, ids: Collection[int]) -> dict[int, int]:
        """Clear ``done_at`` of the user's done rows among *ids*; they return to the inbox as read.

        A row that has no ``read_at`` (it was marked unread after done) becomes
        unread and is merged as :meth:`mark_unread` merges. Returns the same
        mapping as :meth:`mark_unread`.
        """
        return await self._reactivate(
            session, user_id, [Notification.id.in_(list(ids)), Notification.done_at.is_not(None)], reason="updated"
        )

    async def apply(
        self,
        session: AsyncSession,
        user_id: int,
        action: str,
        *,
        ids: Collection[int] | None = None,
        filters: NotificationFilter | None = None,
    ) -> int:
        """Bulk change: *action* on the rows *ids* or, instead, the rows *filters* select; returns how many changed."""
        if action not in ACTIONS:
            raise ValidationError(f"Unknown action {action!r}", field="action")
        if (ids is None) == (filters is None):
            raise ValidationError("Give either ids or a filter", field="ids")
        where = [Notification.id.in_(list(ids))] if ids is not None else (filters or NotificationFilter()).clauses()
        if action == "read":
            return await self._update(session, user_id, "read", [*where, _UNREAD], {"read_at": utcnow()})
        if action == "done":
            return await self._done(session, user_id, where)
        if action == "unread":
            where = [*where, Notification.read_at.is_not(None), Notification.done_at.is_(None)]
            return len(await self._reactivate(session, user_id, where, reason="updated", clear_read=True))
        where = [*where, Notification.done_at.is_not(None)]
        return len(await self._reactivate(session, user_id, where, reason="updated"))

    async def mark_read_for_issue(self, session: AsyncSession, user_id: int, issue_id: int) -> int:
        """Mark the user's unread rows about *issue_id* read: one UPDATE, for the issue page."""
        return await self._update(
            session,
            user_id,
            "read",
            [Notification.issue_id == issue_id, _UNREAD],
            {"read_at": utcnow()},
            about_an_issue=True,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _update(
        self,
        session: AsyncSession,
        user_id: int,
        reason: str,
        where: Sequence[ColumnElement[bool]],
        values: dict[str, Any],
        *,
        about_an_issue: bool = False,
    ) -> int:
        """Apply *values* to the reader's rows matching *where*; the changed rows' count.

        ``about_an_issue`` when *where* matches only an issue's rows, never one about a meeting or a chat (a
        row has one subject, ``ck_notifications_one_subject``): a reader acting for themselves skips their rules.
        """
        narrowed = not about_an_issue or _by_agent(user_id)
        inbox = await reader_inbox_clause(session, user_id) if narrowed else inbox_clause(user_id)
        stmt = (
            update(Notification)
            .where(inbox, *where)
            .values(**values, updated_at=func.now())
            .returning(Notification.id)
            .execution_options(synchronize_session="fetch")
        )
        changed = list((await session.execute(stmt)).scalars())
        if changed:
            _changed(session, user_id, reason, changed)
        return len(changed)

    async def _done(self, session: AsyncSession, user_id: int, where: Sequence[ColumnElement[bool]]) -> int:
        now = utcnow()
        return await self._update(
            session,
            user_id,
            "done",
            [*where, Notification.done_at.is_(None)],
            {"done_at": now, "read_at": func.coalesce(Notification.read_at, now)},
        )

    async def _reactivate(
        self,
        session: AsyncSession,
        user_id: int,
        where: Sequence[ColumnElement[bool]],
        *,
        reason: str,
        clear_read: bool = False,
    ) -> dict[int, int]:
        """Clear ``done_at`` (and ``read_at`` with *clear_read*) of the rows *where* selects, merging groups.

        Locks the rows and every unread row of their groups, then, per group
        that would end up with more than one unread row, keeps the newest and
        folds the others into it. Constant queries plus one statement per
        merged group.
        """
        inbox = await reader_inbox_clause(session, user_id)
        targets = list(
            (
                await session.execute(
                    select(Notification)
                    .where(inbox, *where)
                    .order_by(Notification.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        if not targets:
            return {}
        becoming_unread = [t for t in targets if clear_read or t.read_at is None]
        existing: list[Notification] = []
        if becoming_unread:
            keys = {t.group_key for t in becoming_unread}
            await lock_groups(session, user_id, keys)
            existing = list(
                (
                    await session.execute(
                        select(Notification)
                        .where(inbox, Notification.group_key.in_(keys), _UNREAD)
                        .order_by(Notification.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalars()
            )

        survivors: dict[int, int] = {}
        groups: dict[str, list[Notification]] = defaultdict(list)
        for row in [*existing, *becoming_unread]:
            groups[row.group_key].append(row)
        dropped: list[Notification] = []
        for rows in groups.values():
            newest = max(rows, key=lambda r: (r.last_event_at, r.id))
            rest = [r for r in rows if r is not newest]
            _fold(newest, rest)
            dropped.extend(rest)
            for row in rows:
                survivors[row.id] = newest.id
        if dropped:
            await session.execute(delete(Notification).where(Notification.id.in_([r.id for r in dropped])))
            for row in dropped:
                session.expunge(row)

        dropped_ids = {r.id for r in dropped}
        for row in targets:
            if row.id in dropped_ids:
                continue
            row.done_at = None
            if clear_read:
                row.read_at = None
        await session.flush()

        mapping = {t.id: survivors.get(t.id, t.id) for t in targets}
        _changed(session, user_id, reason, sorted(set(mapping.values())))
        return mapping


_SETTLED: ColumnElement[bool] = or_(Notification.read_at.is_not(None), Notification.done_at.is_not(None))


def purge_statement(*, settled: bool, cutoff: datetime, batch_size: int) -> Delete:
    """Delete the oldest *batch_size* read or done (*settled*) or unread rows whose last event is before *cutoff*.

    Each kind has its own partial index on ``last_event_at``
    (``ix_notifications_purge_settled``, ``ix_notifications_purge_unread``,
    whose predicates these conditions repeat), so a batch is a range scan from
    the oldest row and never reads the rest of the table. The batch is
    collected into an array first (``id = ANY(ARRAY(SELECT ...))``) so Postgres
    runs it once and deletes through the primary key, as the webhook delivery
    purge does.
    """
    state = _SETTLED if settled else _UNREAD
    batch = (
        select(Notification.id)
        .where(state, Notification.last_event_at < cutoff)
        .order_by(Notification.last_event_at)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    return delete(Notification).where(Notification.id == any_(func.array(batch.scalar_subquery())))


async def purge_old_notifications(
    session: AsyncSession,
    retention_days: int,
    *,
    batch_size: int = PURGE_BATCH,
    max_batches: int = PURGE_MAX_BATCHES,
) -> int:
    """Delete read or done rows older than *retention_days* and unread rows older than twice that.

    Age is ``last_event_at``. Each batch is committed on its own. Returns how
    many rows went; ``retention_days`` 0 keeps everything.
    """
    if retention_days <= 0:
        return 0
    now = utcnow()
    total = 0
    cutoffs = ((True, now - timedelta(days=retention_days)), (False, now - timedelta(days=2 * retention_days)))
    for settled, cutoff in cutoffs:
        stmt = purge_statement(settled=settled, cutoff=cutoff, batch_size=batch_size)
        for _ in range(max_batches):
            result = await session.execute(stmt)
            await session.commit()
            count = int(getattr(result, "rowcount", 0) or 0)
            total += count
            if count < batch_size:
                break
    return total
