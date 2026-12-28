"""Write notification rows from domain events, in the writer's transaction.

:func:`write_for_event` is the body of the notification hook,
``domain_events.write_notifications``: every writer (web UI, REST, MCP,
Celery tasks, repository hooks and commit commands, sprint completion) that
changes an issue through the services reaches it, so the same people hear
about the same change whoever made it.

For one event:

1. **Candidates** per the "Who gets what" rules (:func:`_candidates`):

   ===============  ==========================================================
   ``created``      the assignee if not the author: ``assignment``; users
                    mentioned in the description: ``mention`` (none when
                    ``$git`` mirrored the issue); the people named in
                    ``direct_recipient_ids``: ``new_issue``, reason
                    ``mirrored`` (an assignee among them keeps
                    ``assignment``)
   ``updated``      a new assignee: ``assignment``; watchers and the assignee:
                    ``status_change`` when the status changed (the row's
                    ``changes`` list every changed field), else
                    ``issue_change`` for other fields, else ``comment`` for
                    notes alone; users newly mentioned in the description
                    (full old text from ``before.description``, new from the
                    issue; never the journal detail, which is cut at 500
                    characters) or mentioned in the notes: ``mention``
   ``commented``    mentioned users: ``mention``; the author of the parent
                    comment: ``comment`` with reason ``reply``; the assignee
                    and the watchers: ``comment``
   ``deleted``,     nobody
   ``moved``
   ===============  ==========================================================

2. the actor is dropped;
3. only users who can see the issue now are kept
   (``IssueService.users_who_can_view``); for a private note only those who
   may read private notes in the project, or wrote it. Administrators pass
   both by the rule for stored accounts: an administrator agent whose person
   is not an administrator counts with its own roles;
4. one row per user: the strongest reason wins (:data:`REASON_RANK`), then
   the kind (``assignment`` over a field change for a new assignee);
5. preferences (:mod:`specivo.services.notification_preferences`): project
   row, global row, built-in default per category; an actor that is an automation (a service
   account or a reserved ``$`` login) is filtered by the recipient's
   ``agent_activity`` (``all``, ``important``: direct kinds only, ``none``),
   except for the people named in ``direct_recipient_ids`` (the notify list
   and the default assignee of issue mirroring), whatever their row's reason;
   in-app off with e-mail on writes the row already done;
6. all rows are written by one multi-row ``INSERT ... ON CONFLICT DO UPDATE``
   on the unread group index, after one statement that takes every group
   lock in one global order (``notification_store.lock_user_groups``);
7. ``email_due_at`` is set when the e-mail channel is on: now for a direct
   row, now plus the user's ``email_delay_minutes`` otherwise (the earlier
   time wins when the row already had one); rows already due (direct ones)
   are handed to :mod:`specivo.services.notification_email` after commit,
   the rest wait for its sweeper;
8. ``notification.changed`` (``created`` or ``updated``) is queued on each
   recipient's user topic.

The number of queries does not grow with the number of recipients. A problem
in the rules is logged and swallowed: notifications never fail the change that
caused them (a database error has aborted the transaction already and is
raised).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, literal_column, select, union_all
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import GIT_LOGIN
from specivo.core.error_text import describe_error
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import (
    KINDS,
    Notification,
    NotificationCategory,
    NotificationKind,
    NotificationReason,
    category_for,
    change_entry,
    event_entry,
    group_key,
)
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import LiveEvent, user_topic
from specivo.realtime.publisher import publish
from specivo.services import notification_email
from specivo.services.mention_text import strip_format_characters
from specivo.services.notification_email import EMAIL_ONLY_KEY
from specivo.services.notification_preferences import Channels, agent_activity, email_delay, resolve_channels
from specivo.services.notification_store import UPSERT_MERGED_DATA, lock_user_groups

if TYPE_CHECKING:
    from specivo.services.domain_events import IssueEvent

logger = logging.getLogger(__name__)

#: Reasons, strongest first. A reply outranks being the assignee: it is a direct request.
REASON_RANK: dict[str, int] = {
    reason: rank
    for rank, reason in enumerate(
        (
            NotificationReason.MENTIONED,
            NotificationReason.REPLY,
            NotificationReason.ASSIGNED,
            NotificationReason.MIRRORED,
            NotificationReason.AUTHOR,
            NotificationReason.PARTICIPANT,
            NotificationReason.WATCHING,
            NotificationReason.REQUEST_ESCALATED,
            NotificationReason.REQUEST_OVERDUE,
            NotificationReason.REQUEST_ASSIGNED,
        )
    )
}
_KIND_RANK: dict[str, int] = {kind: rank for rank, kind in enumerate(KINDS)}

#: ``session.info`` key of the open :func:`batched` block: the update events it holds back.
_BATCH_KEY = "notification_writer_batch"
#: ``session.info`` key set inside a :func:`muted` block.
_MUTED_KEY = "notification_writer_muted"

_ATTR = "attr"
_STATUS = "status_id"
_ASSIGNEE = "assigned_to_id"
_DESCRIPTION = "description"


@dataclass(frozen=True, slots=True)
class Candidate:
    """One way a user qualifies for a notification about an event."""

    kind: str
    reason: str

    @property
    def rank(self) -> tuple[int, int]:
        return REASON_RANK[self.reason], _KIND_RANK[self.kind]


@dataclass(slots=True)
class RowSpec:
    """One notification row to write (or to merge into the unread row of its group)."""

    user_id: int
    kind: str
    reason: str
    project_id: int
    issue_id: int | None
    journal_id: int | None
    actor_id: int | None
    at: datetime
    changes: list[dict[str, Any]] = field(default_factory=list)
    email_due_at: datetime | None = None
    done: bool = False
    #: Updates of a batch (:func:`batched`) this row stands for, when more than one.
    cascade_issues: int | None = None
    #: The meeting of a ``meeting`` row (``issue_id`` is then None).
    meeting_id: int | None = None
    #: What a ``system`` row is about, ``(type, id)``: kept as ``data["subject"]``.
    subject: tuple[str, int] | None = None
    #: The chat of a ``conversation`` row, and the ids of its requests the row is about, by ``data`` key.
    conversation_id: int | None = None
    requests: dict[str, list[int]] = field(default_factory=dict)

    @property
    def group_key(self) -> str:
        return group_key(
            self.kind, self.issue_id, self.meeting_id, conversation_id=self.conversation_id, subject=self.subject
        )


@dataclass(frozen=True, slots=True)
class WrittenRow:
    id: int
    user_id: int
    inserted: bool
    email_due_at: datetime | None = None


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def strongest(candidates: Iterable[Candidate]) -> Candidate:
    """The candidate that decides a user's one row for an event."""
    return min(candidates, key=lambda c: c.rank)


def is_automation(actor: User | None) -> bool:
    """Whether *actor* is not a person: a service account (an AI agent) or a reserved ``$`` login."""
    return actor is not None and (bool(actor.is_service_account) or actor.is_system_principal)


def agent_filter_allows(user: User, category: str) -> bool:
    """Whether *user* hears about an automation's event of *category* (``agent_activity``)."""
    setting = agent_activity(user)
    if setting == "all":
        return True
    if setting == "important":
        return category == NotificationCategory.DIRECT
    return False


def can_be_mailed(user: User) -> bool:
    """Service accounts and users without an address never get mail."""
    return notification_email.can_be_mailed(user)


def _attr_changes(event: IssueEvent) -> list[tuple[str, str | None, str | None]]:
    return [(key, old, new) for prop, key, old, new in event.changes if prop == _ATTR]


def _mention_logins(text: str | None) -> list[str]:
    from specivo.services.mention_service import MentionService

    return MentionService().parse_mentions(text or "")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def write_for_event(session: AsyncSession, event: IssueEvent) -> None:
    """Write the notification rows of *event*.

    A problem in the rules (a malformed preference, a recipient that cannot
    be resolved) is logged and swallowed, so it never fails the change. A
    database error is not: it has already aborted the transaction, which
    cannot commit the change anyway. (No savepoint: it would cost two
    statements per event and a failed write here means a bug, not a state
    to recover from.)
    """
    if event.kind not in ("created", "updated", "commented") or session.info.get(_MUTED_KEY):
        return
    batch = session.info.get(_BATCH_KEY)
    if batch is not None and event.kind == "updated":
        batch.append(event)
        return
    try:
        await _store(session, await _rows(session, event))
    except DBAPIError:
        raise
    except Exception as exc:  # noqa: BLE001 - notifications never fail the change itself
        logger.warning(
            "Could not write notifications for %s of issue %s (%s)",
            event.kind,
            getattr(event.issue, "id", None),
            describe_error(exc),
        )


@contextmanager
def muted(session: AsyncSession) -> Iterator[None]:
    """Write no notifications for the issue events inside the block; the changes themselves are written."""
    before = session.info.get(_MUTED_KEY, False)
    session.info[_MUTED_KEY] = True
    try:
        yield
    finally:
        session.info[_MUTED_KEY] = before


@asynccontextmanager
async def batched(session: AsyncSession) -> AsyncIterator[None]:
    """Write one notification per recipient for all issue updates made inside the block.

    For one actor changing many issues at once (a scheduling cascade): each
    recipient gets the row of the first update they would hear about (the
    strongest, when another is stronger), and that row's event records in
    ``cascade_issues`` how many of the updates reached them (only issues they
    may see count), instead of one row per issue. Comments and new issues are
    written as usual. Nothing is written when the block raises. Not reentrant:
    an inner block joins the outer one.
    """
    if _BATCH_KEY in session.info:
        yield
        return
    events: list[IssueEvent] = []
    session.info[_BATCH_KEY] = events
    try:
        yield
    finally:
        session.info.pop(_BATCH_KEY, None)
    try:
        await _store(session, await _summary_rows(session, events))
    except DBAPIError:
        raise
    except Exception:  # notifications never fail the change itself
        logger.exception("Could not write the notifications of %d batched updates", len(events))


async def _summary_rows(session: AsyncSession, events: Sequence[IssueEvent]) -> list[RowSpec]:
    """One row per recipient over *events*: the strongest of their rows (the first on a tie), with the count."""
    chosen: dict[int, RowSpec] = {}
    counts: dict[int, int] = defaultdict(int)
    for event in events:
        for row in await _rows(session, event):
            counts[row.user_id] += 1
            current = chosen.get(row.user_id)
            if current is None or _row_rank(row) < _row_rank(current):
                chosen[row.user_id] = row
    for user_id, row in chosen.items():
        if counts[user_id] > 1:
            row.cascade_issues = counts[user_id]
    return list(chosen.values())


def _row_rank(row: RowSpec) -> tuple[int, int, int]:
    return REASON_RANK[row.reason], _KIND_RANK[row.kind], 0 if not row.done else 1


async def _rows(session: AsyncSession, event: IssueEvent) -> list[RowSpec]:
    """The rows *event* writes: one per recipient who may see it and wants it on some channel."""
    issue = event.issue
    candidates = await _candidates(session, event)
    users = await _recipients(session, event, candidates)
    if not users:
        return []
    chosen = {user.id: strongest(candidates[user.id]) for user in users}
    channels = await resolve_channels(
        session, issue.project_id, {(uid, category_for(c.kind, c.reason)) for uid, c in chosen.items()}
    )
    journal, actor = event.journal, event.actor
    template = RowSpec(
        user_id=0,
        kind="",
        reason="",
        project_id=issue.project_id,
        issue_id=issue.id,
        journal_id=journal.id if journal is not None else None,
        actor_id=actor.id if actor is not None else None,
        at=utcnow(),
        changes=[change_entry(key, old, new) for key, old, new in _attr_changes(event)],
    )
    automation = is_automation(actor)
    named = set(event.direct_recipient_ids)
    rows = [row_for(template, user, chosen[user.id], channels, automation and user.id not in named) for user in users]
    return [row for row in rows if row is not None]


async def _recipients(session: AsyncSession, event: IssueEvent, candidates: dict[int, list[Candidate]]) -> list[User]:
    """The candidates other than the actor who may see the issue (and the note, for a private one)."""
    if event.actor is not None:
        candidates.pop(event.actor.id, None)
    if not candidates:
        return []

    from specivo.services.issue_service import IssueService

    users = await IssueService().users_who_can_view(session, event.issue, list(candidates))
    journal = event.journal
    if journal is not None and journal.is_private and users:
        users = await _private_note_readers(session, event.issue, users, journal.user_id)
    return users


def row_for(
    template: RowSpec,
    user: User,
    candidate: Candidate,
    channels: dict[tuple[int, str], Channels],
    automation: bool,
) -> RowSpec | None:
    """*user*'s row for the event of *template*, or None when their preferences want it on no channel."""
    category = category_for(candidate.kind, candidate.reason)
    if automation and not agent_filter_allows(user, category):
        return None
    in_app, email = channels[(user.id, category)]
    email = email and can_be_mailed(user)
    if not in_app and not email:
        return None
    now = template.at
    email_due_at = None
    if email:
        email_due_at = now if category == NotificationCategory.DIRECT else now + email_delay(user)
    return replace(
        template,
        user_id=user.id,
        kind=candidate.kind,
        reason=candidate.reason,
        email_due_at=email_due_at,
        done=not in_app,
    )


async def store(session: AsyncSession, rows: Sequence[RowSpec]) -> None:
    """Write *rows* built outside the issue rules (meetings, requests of chats), exactly as an event's rows are."""
    await _store(session, rows)


async def _store(session: AsyncSession, rows: Sequence[RowSpec]) -> None:
    """Write *rows*, announce them on each recipient's topic and hand the mail that is due now."""
    if not rows:
        return
    now = max(row.at for row in rows)
    written = await upsert_rows(session, rows)
    for row in written:
        publish(
            session,
            LiveEvent(
                type=MessageType.NOTIFICATION_CHANGED,
                topics=(user_topic(row.user_id),),
                payload={"reason": "created" if row.inserted else "updated", "notification_id": row.id},
            ),
        )
    # Due now (a direct request, or a pending mail merged into): mailed right after commit.
    notification_email.queue_due(
        session, (row.id for row in written if row.email_due_at is not None and row.email_due_at <= now)
    )


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------


class _Candidates:
    """Collects every way each user qualifies for one event."""

    def __init__(self, issue: Issue) -> None:
        self.issue = issue
        self.by_user: dict[int, list[Candidate]] = defaultdict(list)

    def add(self, user_ids: Iterable[int | None], kind: str, reason: str) -> None:
        for uid in user_ids:
            if uid is not None:
                self.by_user[int(uid)].append(Candidate(kind, reason))

    def mentions(self, user_ids: Iterable[int]) -> None:
        self.add(user_ids, NotificationKind.MENTION, NotificationReason.MENTIONED)

    def followers(self, user_ids: Iterable[int], kind: str) -> None:
        """The watchers and the assignee, as ``assigned``, ``author`` or ``watching``."""
        for uid in user_ids:
            if uid == self.issue.assigned_to_id:
                reason = NotificationReason.ASSIGNED
            elif uid == self.issue.author_id:
                reason = NotificationReason.AUTHOR
            else:
                reason = NotificationReason.WATCHING
            self.by_user[uid].append(Candidate(kind, reason))


async def _candidates(session: AsyncSession, event: IssueEvent) -> dict[int, list[Candidate]]:
    """Every way each user qualifies for *event*, before the actor, visibility and preferences."""
    found = _Candidates(event.issue)
    if event.kind == "created":
        await _created(session, event, found)
    elif event.kind == "updated":
        await _updated(session, event, found)
    else:
        await _commented(session, event, found)
    return found.by_user


async def _created(session: AsyncSession, event: IssueEvent, found: _Candidates) -> None:
    issue = event.issue
    if issue.assigned_to_id is not None and issue.assigned_to_id != issue.author_id:
        found.add([issue.assigned_to_id], NotificationKind.ASSIGNMENT, NotificationReason.ASSIGNED)
    found.add(event.direct_recipient_ids, NotificationKind.NEW_ISSUE, NotificationReason.MIRRORED)
    if not _is_git(event.actor):
        # A mirrored issue's text is an outsider's: it never mentions anyone.
        found.mentions(await _mentioned_ids(session, _mention_logins(issue.description), event.actor))


def _is_git(actor: User | None) -> bool:
    return actor is not None and actor.is_system_principal and actor.login == GIT_LOGIN


async def _updated(session: AsyncSession, event: IssueEvent, found: _Candidates) -> None:
    issue = event.issue
    attrs = {key: (old, new) for key, old, new in _attr_changes(event)}
    if _ASSIGNEE in attrs and issue.assigned_to_id is not None:
        found.add([issue.assigned_to_id], NotificationKind.ASSIGNMENT, NotificationReason.ASSIGNED)
    # A status change carries the other changes of the same edit in its row's ``changes``.
    follower_kind: str | None = None
    if _STATUS in attrs:
        follower_kind = NotificationKind.STATUS_CHANGE
    elif attrs:
        follower_kind = NotificationKind.ISSUE_CHANGE
    elif event.journal is not None and event.journal.notes:
        follower_kind = NotificationKind.COMMENT  # notes alone are a comment
    if follower_kind is not None:
        found.followers(await _followers(session, issue), follower_kind)
    logins: list[str] = []
    if _DESCRIPTION in attrs and not _is_git(event.actor):
        # An edit $git mirrored is an outsider's text too: it never mentions anyone.
        # The full texts: the journal detail is cut at 500 characters, which
        # would miss later mentions and cut a login in two at the boundary.
        old_text = event.before.description if event.before is not None else attrs[_DESCRIPTION][0]
        # Without format characters: an @login kept from a mention by a zero-width
        # space (a mirrored issue) is not new when an edit drops the space.
        before = set(_mention_logins(strip_format_characters(old_text or "")))
        logins += [login for login in _mention_logins(issue.description) if login not in before]
    if event.journal is not None:
        logins += _mention_logins(event.journal.notes)
    found.mentions(await _mentioned_ids(session, list(dict.fromkeys(logins)), event.actor))


async def _commented(session: AsyncSession, event: IssueEvent, found: _Candidates) -> None:
    found.mentions(event.mentioned_user_ids)
    journal = event.journal
    if journal is not None and journal.reply_to_id is not None:
        parent_author = await session.scalar(select(Journal.user_id).where(Journal.id == journal.reply_to_id))
        found.add([parent_author], NotificationKind.COMMENT, NotificationReason.REPLY)
    found.followers(await _followers(session, event.issue), NotificationKind.COMMENT)


async def _followers(session: AsyncSession, issue: Issue) -> list[int]:
    """The watchers and the assignee of *issue*, each once."""
    from specivo.services.watcher_service import WatcherService

    watchers = [user.id for user in await WatcherService().list_watchers(session, issue)]
    return list(dict.fromkeys([*([issue.assigned_to_id] if issue.assigned_to_id else []), *watchers]))


async def _mentioned_ids(session: AsyncSession, logins: Sequence[str], actor: User | None) -> list[int]:
    if not logins:
        return []
    from specivo.services.mention_service import MentionService

    return [user.id for user in await MentionService().users_by_logins(session, logins, actor)]


# ---------------------------------------------------------------------------
# Visibility of a private note
# ---------------------------------------------------------------------------


async def _private_note_readers(
    session: AsyncSession, issue: Issue, users: Sequence[User], note_author_id: int | None
) -> list[User]:
    """The users among *users* who may read a private note of *issue*'s project, or wrote it.

    *View private notes* through a membership role (direct or through a
    group), else on a public project the Non member and anonymous roles;
    administrators hold every permission, by the rule for stored accounts
    (``acting_principal.admin_account_ids``: an administrator agent of a
    person who is not an administrator counts with its roles only). An
    agent working for a person needs its person to hold it too, as its reads
    do (``permission_service._person_reads``). A constant number of queries.
    """
    from specivo.services.acting_principal import admin_account_ids

    admins = await admin_account_ids(session, [u.id for u in users if u.is_admin and u.id != note_author_id])
    to_check = [u.id for u in users if u.id not in admins and u.id != note_author_id]
    granted = await _private_note_grants(session, issue, to_check) if to_check else set()
    granted = await _bound_to_persons(session, issue, users, granted)
    return [u for u in users if u.id in admins or u.id == note_author_id or u.id in granted]


async def _bound_to_persons(session: AsyncSession, issue: Issue, users: Sequence[User], granted: set[int]) -> set[int]:
    """*granted* without the agents whose person may not read the project's private notes (one batch)."""
    from specivo.services.acting_principal import admin_account_ids

    persons = {
        u.id: u.works_for_id for u in users if u.id in granted and u.is_service_account and u.works_for_id is not None
    }
    if not persons:
        return granted
    person_ids = sorted(set(persons.values()))
    admin_persons = await admin_account_ids(session, person_ids)
    others = [pid for pid in person_ids if pid not in admin_persons]
    reading = admin_persons | (await _private_note_grants(session, issue, others) if others else set())
    return {uid for uid in granted if uid not in persons or persons[uid] in reading}


async def _private_note_grants(session: AsyncSession, issue: Issue, user_ids: list[int]) -> set[int]:
    """The ids among *user_ids* whose roles in *issue*'s project grant *view private notes*."""
    from specivo.models.user_group import UserGroupMember
    from specivo.services.permission_service import Permission, role_grants

    direct = select(Member.user_id.label("user_id"), Member.id.label("member_id")).where(
        Member.project_id == issue.project_id, Member.user_id.in_(user_ids)
    )
    via_group = (
        select(UserGroupMember.user_id, Member.id)
        .join(Member, Member.group_id == UserGroupMember.group_id)
        .where(Member.project_id == issue.project_id, UserGroupMember.user_id.in_(user_ids))
    )
    principals = union_all(direct, via_group).subquery()
    rows = await session.execute(
        select(principals.c.user_id, Role.permissions)
        .select_from(principals)
        .outerjoin(MemberRole, MemberRole.member_id == principals.c.member_id)
        .outerjoin(Role, Role.id == MemberRole.role_id)
    )
    granted: set[int] = set()
    members: set[int] = set()
    for user_id, permissions in rows:
        members.add(user_id)
        if permissions is not None and role_grants(permissions, Permission.VIEW_PRIVATE_NOTES):
            granted.add(user_id)
    outsiders = [uid for uid in user_ids if uid not in members]
    if outsiders and await _non_members_read_private_notes(session, issue):
        granted.update(outsiders)
    return granted


async def _non_members_read_private_notes(session: AsyncSession, issue: Issue) -> bool:
    """Whether, on a public project, the Non member or anonymous role grants *view private notes*."""
    from specivo.services.permission_service import Permission, anonymous_role, get_non_member_role

    project = await session.get(Project, issue.project_id)
    if project is None or not project.is_public:
        return False
    fallback = [await get_non_member_role(session), await anonymous_role(session, project)]
    return any(role is not None and role.grants(Permission.VIEW_PRIVATE_NOTES) for role in fallback)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _row_data(row: RowSpec) -> dict[str, Any]:
    """The ``data`` a new row of *row* starts with: its one event, its actor, and the flags it carries."""
    data: dict[str, Any] = {
        "events": [
            event_entry(
                journal_id=row.journal_id,
                actor_id=row.actor_id,
                at=row.at,
                changes=row.changes,
                cascade_issues=row.cascade_issues,
            )
        ],
        "actor_ids": [row.actor_id] if row.actor_id is not None else [],
    }
    if row.done:
        data[EMAIL_ONLY_KEY] = True
    if row.subject is not None:
        data["subject"] = {"type": row.subject[0], "id": row.subject[1]}
    return data | row.requests


async def upsert_rows(session: AsyncSession, rows: Sequence[RowSpec]) -> list[WrittenRow]:
    """Write *rows* with one statement, each merging into its user's unread row of the same group.

    Takes the group locks of all unread rows first, in one statement and one
    global order. A merge adds one to ``event_count``, appends the event to
    ``data.events`` (the newest :data:`~specivo.models.notification.MAX_EVENTS`
    kept), puts the actor first in ``data.actor_ids``, takes the latest
    journal, actor and time, keeps the stronger reason and the earlier
    pending ``email_due_at``. A row written done (in-app off, e-mail on)
    never merges, and is flagged ``email_only`` in ``data`` so the e-mail
    sweeper still mails it. At most one row per user and group per call.
    """
    if not rows:
        return []
    await lock_user_groups(session, ((r.user_id, r.group_key) for r in rows if not r.done))
    values = [
        {
            "user_id": row.user_id,
            "kind": row.kind,
            "reason": row.reason,
            "project_id": row.project_id,
            "issue_id": row.issue_id,
            "meeting_id": row.meeting_id,
            "conversation_id": row.conversation_id,
            "journal_id": row.journal_id,
            "actor_id": row.actor_id,
            "group_key": row.group_key,
            "event_count": 1,
            "data": _row_data(row),
            "last_event_at": row.at,
            "email_due_at": row.email_due_at,
            "read_at": row.at if row.done else None,
            "done_at": row.at if row.done else None,
        }
        for row in rows
    ]
    stmt = pg_insert(Notification).values(values)
    reason_order = "ARRAY[" + ", ".join(f"'{r}'" for r in REASON_RANK) + "]::text[]"
    upsert: Any = stmt.on_conflict_do_update(
        index_elements=[Notification.user_id, Notification.group_key],
        index_where=Notification.read_at.is_(None) & Notification.done_at.is_(None),
        set_={
            "event_count": Notification.event_count + 1,
            "actor_id": stmt.excluded.actor_id,
            "journal_id": stmt.excluded.journal_id,
            "last_event_at": stmt.excluded.last_event_at,
            "reason": literal_column(
                f"CASE WHEN array_position({reason_order}, excluded.reason)"
                f" < array_position({reason_order}, notifications.reason)"
                " THEN excluded.reason ELSE notifications.reason END"
            ),
            # LEAST ignores nulls: set when none is pending, else keep the earlier.
            "email_due_at": func.least(Notification.email_due_at, stmt.excluded.email_due_at),
            "data": UPSERT_MERGED_DATA,
            "updated_at": func.now(),
        },
    ).returning(
        Notification.id,
        Notification.user_id,
        literal_column("(xmax = 0)").label("inserted"),
        Notification.email_due_at,
    )
    result = await session.execute(upsert)
    return [WrittenRow(int(rid), int(uid), bool(inserted), due) for rid, uid, inserted, due in result.all()]
