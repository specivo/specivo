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
                    mentioned in the description: ``mention``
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
   may read private notes in the project, or wrote it;
4. one row per user: the strongest reason wins (:data:`REASON_RANK`), then
   the kind (``assignment`` over a field change for a new assignee);
5. preferences: project row, global row, built-in default per category
   (:data:`DEFAULT_CHANNELS`); an actor that is an automation (a service
   account or a reserved ``$`` login) is filtered by the recipient's
   ``agent_activity`` (``all``, ``important``: direct kinds only, ``none``);
   in-app off with e-mail on writes the row already done;
6. all rows are written by one multi-row ``INSERT ... ON CONFLICT DO UPDATE``
   on the unread group index, after one statement that takes every group
   lock in one global order (``notification_store.lock_user_groups``);
7. ``email_due_at`` is set when the e-mail channel is on: now for a direct
   row, now plus the user's ``email_delay_minutes`` otherwise (the earlier
   time wins when the row already had one); the mail itself is handed to
   :mod:`specivo.services.notification_mail`, sent after commit;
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
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, literal_column, or_, select, union_all
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import (
    KINDS,
    Notification,
    NotificationCategory,
    NotificationKind,
    NotificationPreference,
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
from specivo.services import notification_mail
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
            NotificationReason.AUTHOR,
            NotificationReason.WATCHING,
        )
    )
}
_KIND_RANK: dict[str, int] = {kind: rank for rank, kind in enumerate(KINDS)}

#: Built-in ``(in_app, email)`` per category, used when the user has no preference row.
DEFAULT_CHANNELS: dict[str, tuple[bool, bool]] = {
    NotificationCategory.DIRECT: (True, True),
    NotificationCategory.COMMENTS: (True, True),
    # Owner decision: no mail for status and field changes unless the user turns it on.
    NotificationCategory.CHANGES: (True, False),
    NotificationCategory.SYSTEM: (True, True),
}

AGENT_ACTIVITY_VALUES = ("all", "important", "none")
DEFAULT_AGENT_ACTIVITY = "all"
DEFAULT_EMAIL_DELAY_MINUTES = 10
MAX_EMAIL_DELAY_MINUTES = 60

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
    issue_id: int
    journal_id: int | None
    actor_id: int | None
    at: datetime
    changes: list[dict[str, Any]] = field(default_factory=list)
    email_due_at: datetime | None = None
    done: bool = False

    @property
    def group_key(self) -> str:
        return group_key(self.kind, self.issue_id)


@dataclass(frozen=True, slots=True)
class WrittenRow:
    id: int
    user_id: int
    inserted: bool


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def strongest(candidates: Iterable[Candidate]) -> Candidate:
    """The candidate that decides a user's one row for an event."""
    return min(candidates, key=lambda c: c.rank)


def is_automation(actor: User | None) -> bool:
    """Whether *actor* is not a person: a service account (an AI agent) or a reserved ``$`` login."""
    return actor is not None and (bool(actor.is_service_account) or actor.is_system_principal)


def _notification_settings(user: User) -> Mapping[str, Any]:
    prefs = user.preferences if isinstance(user.preferences, dict) else {}
    settings = prefs.get("notifications")
    return settings if isinstance(settings, dict) else {}


def agent_activity(user: User) -> str:
    """The user's ``agent_activity`` setting: ``all`` (default), ``important`` or ``none``."""
    value = _notification_settings(user).get("agent_activity")
    return value if value in AGENT_ACTIVITY_VALUES else DEFAULT_AGENT_ACTIVITY


def email_delay(user: User) -> timedelta:
    """The user's ``email_delay_minutes``, 0 to 60, default 10."""
    raw = _notification_settings(user).get("email_delay_minutes", DEFAULT_EMAIL_DELAY_MINUTES)
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        minutes = DEFAULT_EMAIL_DELAY_MINUTES
    return timedelta(minutes=min(max(minutes, 0), MAX_EMAIL_DELAY_MINUTES))


def live_announcements(user: User) -> bool:
    """The user's ``live_announcements`` setting: screen reader announcements of live changes, default on."""
    value = _notification_settings(user).get("live_announcements", True)
    return value if isinstance(value, bool) else True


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
    return not user.is_service_account and bool(user.email)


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
    if event.kind not in ("created", "updated", "commented"):
        return
    try:
        await _write(session, event)
    except DBAPIError:
        raise
    except Exception:  # notifications never fail the change itself
        logger.exception(
            "Could not write notifications for %s of issue %s", event.kind, getattr(event.issue, "id", None)
        )


async def _write(session: AsyncSession, event: IssueEvent) -> None:
    issue = event.issue
    actor = event.actor
    candidates = await _candidates(session, event)
    if actor is not None:
        candidates.pop(actor.id, None)
    if not candidates:
        return

    from specivo.services.issue_service import IssueService

    users = await IssueService().users_who_can_view(session, issue, list(candidates))
    journal = event.journal
    if journal is not None and journal.is_private and users:
        users = await _private_note_readers(session, issue, users, journal.user_id)
    if not users:
        return

    chosen = {user.id: strongest(candidates[user.id]) for user in users}
    channels = await _channels(
        session, issue.project_id, {(uid, category_for(c.kind, c.reason)) for uid, c in chosen.items()}
    )

    now = utcnow()
    automation = is_automation(actor)
    changes = [change_entry(key, old, new) for key, old, new in _attr_changes(event)]
    journal_id = journal.id if journal is not None else None
    actor_id = actor.id if actor is not None else None
    rows: list[RowSpec] = []
    mails: list[notification_mail.IssueMail] = []
    for user in users:
        candidate = chosen[user.id]
        category = category_for(candidate.kind, candidate.reason)
        if automation and not agent_filter_allows(user, category):
            continue
        in_app, email = channels[(user.id, category)]
        email = email and can_be_mailed(user)
        if not in_app and not email:
            continue
        email_due_at = None
        if email:
            email_due_at = now if category == NotificationCategory.DIRECT else now + email_delay(user)
            mails.append(_mail(event, user, candidate.kind, now))
        rows.append(
            RowSpec(
                user_id=user.id,
                kind=candidate.kind,
                reason=candidate.reason,
                project_id=issue.project_id,
                issue_id=issue.id,
                journal_id=journal_id,
                actor_id=actor_id,
                at=now,
                changes=changes,
                email_due_at=email_due_at,
                done=not in_app,
            )
        )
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
    for mail in mails:
        notification_mail.queue_mail(session, mail)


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
    found.mentions(await _mentioned_ids(session, _mention_logins(issue.description), event.actor))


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
    if _DESCRIPTION in attrs:
        # The full texts: the journal detail is cut at 500 characters, which
        # would miss later mentions and cut a login in two at the boundary.
        old_text = event.before.description if event.before is not None else attrs[_DESCRIPTION][0]
        before = set(_mention_logins(old_text))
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
    admins hold every permission. A constant number of queries.
    """
    from specivo.models.user_group import UserGroupMember
    from specivo.services.permission_service import Permission, anonymous_role, get_non_member_role, role_grants

    to_check = [u.id for u in users if not u.is_admin and u.id != note_author_id]
    granted: set[int] = set()
    if to_check:
        direct = select(Member.user_id.label("user_id"), Member.id.label("member_id")).where(
            Member.project_id == issue.project_id, Member.user_id.in_(to_check)
        )
        via_group = (
            select(UserGroupMember.user_id, Member.id)
            .join(Member, Member.group_id == UserGroupMember.group_id)
            .where(Member.project_id == issue.project_id, UserGroupMember.user_id.in_(to_check))
        )
        principals = union_all(direct, via_group).subquery()
        rows = await session.execute(
            select(principals.c.user_id, Role.permissions)
            .select_from(principals)
            .outerjoin(MemberRole, MemberRole.member_id == principals.c.member_id)
            .outerjoin(Role, Role.id == MemberRole.role_id)
        )
        members: set[int] = set()
        for user_id, permissions in rows:
            members.add(user_id)
            if permissions is not None and role_grants(permissions, Permission.VIEW_PRIVATE_NOTES):
                granted.add(user_id)
        outsiders = [uid for uid in to_check if uid not in members]
        if outsiders:
            project = await session.get(Project, issue.project_id)
            if project is not None and project.is_public:
                fallback = [await get_non_member_role(session), await anonymous_role(session, project)]
                if any(role is not None and role.grants(Permission.VIEW_PRIVATE_NOTES) for role in fallback):
                    granted.update(outsiders)
    return [u for u in users if u.is_admin or u.id == note_author_id or u.id in granted]


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------


async def _channels(
    session: AsyncSession, project_id: int, wanted: Collection[tuple[int, str]]
) -> dict[tuple[int, str], tuple[bool, bool]]:
    """``(in_app, email)`` per ``(user_id, category)``: the project row, else the global row, else the default.

    One query for every user and category of the event.
    """
    if not wanted:
        return {}
    user_ids = {uid for uid, _category in wanted}
    categories = {category for _uid, category in wanted}
    rows = await session.execute(
        select(
            NotificationPreference.user_id,
            NotificationPreference.project_id,
            NotificationPreference.category,
            NotificationPreference.in_app,
            NotificationPreference.email,
        ).where(
            NotificationPreference.user_id.in_(user_ids),
            NotificationPreference.category.in_(categories),
            or_(NotificationPreference.project_id == project_id, NotificationPreference.project_id.is_(None)),
        )
    )
    project_rows: dict[tuple[int, str], tuple[bool, bool]] = {}
    global_rows: dict[tuple[int, str], tuple[bool, bool]] = {}
    for user_id, pref_project_id, category, in_app, email in rows:
        target = global_rows if pref_project_id is None else project_rows
        target[(user_id, category)] = (bool(in_app), bool(email))
    return {key: project_rows.get(key) or global_rows.get(key) or DEFAULT_CHANNELS[key[1]] for key in wanted}


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


async def upsert_rows(session: AsyncSession, rows: Sequence[RowSpec]) -> list[WrittenRow]:
    """Write *rows* with one statement, each merging into its user's unread row of the same group.

    Takes the group locks of all unread rows first, in one statement and one
    global order. A merge adds one to ``event_count``, appends the event to
    ``data.events`` (the newest :data:`~specivo.models.notification.MAX_EVENTS`
    kept), puts the actor first in ``data.actor_ids``, takes the latest
    journal, actor and time, keeps the stronger reason and the earlier
    pending ``email_due_at``. A row written done (in-app off, e-mail on)
    never merges. At most one row per user and group per call.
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
            "journal_id": row.journal_id,
            "actor_id": row.actor_id,
            "group_key": row.group_key,
            "event_count": 1,
            "data": {
                "events": [
                    event_entry(journal_id=row.journal_id, actor_id=row.actor_id, at=row.at, changes=row.changes)
                ],
                "actor_ids": [row.actor_id] if row.actor_id is not None else [],
            },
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
    ).returning(Notification.id, Notification.user_id, literal_column("(xmax = 0)").label("inserted"))
    result = await session.execute(upsert)
    return [WrittenRow(int(rid), int(uid), bool(inserted)) for rid, uid, inserted in result.all()]


def _mail(event: IssueEvent, user: User, kind: str, now: datetime) -> notification_mail.IssueMail:
    issue = event.issue
    journal = event.journal
    # A comment, or a mention in a comment (not one in a description).
    with_comment = journal is not None and (
        kind == NotificationKind.COMMENT or (kind == NotificationKind.MENTION and bool(journal.notes))
    )
    return notification_mail.IssueMail(
        kind=kind,
        to_email=user.email,
        language=user.language,
        timezone=user.timezone,
        issue_id=issue.id,
        issue_key=issue.display_key,
        issue_subject=issue.subject,
        project_id=issue.project_id,
        actor_id=event.actor.id if event.actor is not None else None,
        actor_name=event.actor.display_name if event.actor is not None else None,
        occurred_at=now,
        journal_id=journal.id if with_comment and journal is not None else None,
        comment_text=(journal.notes or "") if with_comment and journal is not None else None,
    )
