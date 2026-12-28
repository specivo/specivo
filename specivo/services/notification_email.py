"""Notification e-mail, driven from the notification rows.

E-mail is a delayed copy of what is still unread in the inbox. The
notification writer sets ``email_due_at`` on a row whose e-mail channel is on:
now for a direct request (mention, assignment, reply), now plus the user's
``email_delay_minutes`` for the rest; a merge keeps the earlier pending time.
This module sends the mail when that time comes.

Two paths reach :func:`deliver_due`, which does the work under row locks:

* **Immediate.** The writer hands the rows it wrote that are already due to
  :func:`queue_due`. After the outermost transaction commits they go to the
  Celery task ``deliver_notification_emails`` (never before commit; a
  rollback, or a rolled-back savepoint, drops them). The publish runs on a
  small thread pool, so a slow broker never blocks the event loop.
* **Sweeper.** The beat task ``sweep_notification_emails`` runs every minute
  and takes every row with ``email_due_at <= now`` (:func:`sweep`, batches
  of :data:`BATCH_SIZE`, at most :data:`SWEEP_BUDGET_SECONDS`): delayed rows,
  and rows whose immediate hand-off was lost (broker down at commit time).

Each batch (:func:`claim_due`) locks its rows with ``FOR UPDATE SKIP LOCKED``,
so two runs never take the same row, builds the mails with a number of
queries that grows with the recipients and projects of the batch, not with
its rows, settles the rows and commits; only then are the mails queued
(:func:`send`). For each row:

* the row is still unread and not done (or it was written done because the
  user's in-app channel is off: then e-mail is its only channel), the
  recipient can be mailed (active, a person, with an address), may still see
  the issue and still has e-mail on for the category: **one** mail covering
  the events since ``emailed_event_count``, rendered now, in the recipient's
  language and timezone;
* otherwise nothing is sent.

Either way ``email_due_at`` is cleared and ``emailed_event_count`` set to
``event_count``, so the next event that merges into the row starts a new
mail with only what is new. A row whose mail cannot be built or rendered is
logged and settled, so it never blocks the sweep. A mail that cannot be
queued because the broker is down is put back as due (:func:`release`);
any other refusal is logged and the mail dropped.

The mail keeps the content and headers of one event mail: the same subject
per issue, threading and ``X-Specivo-*`` (:mod:`specivo.core.mail_headers`,
through the e-mail channel). A mail that covers several events starts with
the grouped sentence ("3 comments by Maya and Ivan") and lists each event
with its time, comment and files.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.i18n import recipient_locale
from specivo.core.mail_reply_token import issue as issue_reply_token
from specivo.core.sql_ids import id_in
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.notification import Notification, NotificationKind, category_for
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.channels.base import NotificationChannel, NotificationPayload
from specivo.services.mail_reply_settings import ReplyTokenSettings, get_reply_token_settings
from specivo.services.notification_email_chats import ChatMail
from specivo.services.notification_email_chats import build as build_chat_mails
from specivo.services.notification_email_payload import IssueMail, MailEvent, build_payload
from specivo.services.notification_email_payload import issue_url as issue_url
from specivo.services.permission_service import Permission, clear_role_cache, projects_granting

logger = logging.getLogger(__name__)

#: Rows locked and mailed per batch (one transaction each); small, so the row locks are short.
BATCH_SIZE = 25
#: Batches one sweep takes at most; the rest waits for the next minute.
MAX_BATCHES = 200
#: A sweep starts no new batch after this many seconds: it must end well before its beat lock (300 s) expires.
SWEEP_BUDGET_SECONDS = 240.0
#: How long :func:`wait_for_hand_offs` waits for hand-offs in flight.
HAND_OFF_WAIT_SECONDS = 5.0
#: ``data`` flag of a row written done because the in-app channel is off: e-mail is its only channel.
EMAIL_ONLY_KEY = "email_only"

#: ``session.info`` key: ids of rows written in this transaction that are due now.
_PENDING_KEY = "notification_email_due"
#: Journal detail property of a file attached to an issue.
_ATTACHMENT = "attachment"

# The hand-off after commit publishes to the broker on these threads, never on the event loop.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="notification-mail")
_inflight: set[Future[None]] = set()
_inflight_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Who is mailed
# ---------------------------------------------------------------------------


def can_be_mailed(user: User) -> bool:
    """Only active people with an address get mail: never service accounts or reserved ``$`` logins."""
    return user.status == "active" and not user.is_service_account and not user.is_system_principal and bool(user.email)


def wants_mail(row: Notification) -> bool:
    """Whether *row* still asks for mail: unread and not done, or written done for e-mail only.

    A row the user read or marked done in the meantime gets none: the inbox is
    the authoritative place and the mail is only a copy of what is unread.
    """
    if row.read_at is None and row.done_at is None:
        return True
    return row.done_at is not None and bool((row.data or {}).get(EMAIL_ONLY_KEY))


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Outgoing:
    """One rendered mail of a claimed row, sent after the claim commits."""

    row_id: int
    to_email: str
    payload: NotificationPayload
    #: ``emailed_event_count`` before the claim, restored when the mail cannot be queued.
    emailed_before: int
    #: ``event_count`` the claim settled the row at.
    settled_at: int


@dataclass(slots=True)
class Claim:
    """What :func:`claim_due` took: the rows locked and settled, and the mails to send."""

    selected: int = 0
    outgoing: list[Outgoing] = field(default_factory=list)


@dataclass(slots=True)
class Delivery:
    """What one :func:`deliver_due` call did."""

    selected: int = 0
    sent: int = 0
    #: The broker is down: the mails not queued were put back as due.
    stopped: bool = False


def _email_channel() -> NotificationChannel:
    from specivo.services.channels.registry import get_channel, register_core_channels

    channel = get_channel("email")
    if channel is None:
        register_core_channels()
        channel = get_channel("email")
    if channel is None:  # pragma: no cover - register_core_channels registers it
        raise RuntimeError("the e-mail channel is not registered")
    return channel


def broker_down(exc: BaseException) -> bool:
    """Whether *exc* means the broker cannot be reached (so every later mail would fail too)."""
    from kombu.exceptions import OperationalError
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    return isinstance(exc, OperationalError | RedisConnectionError | RedisTimeoutError | ConnectionError | TimeoutError)


async def claim_due(
    session: AsyncSession,
    *,
    ids: Iterable[int] | None = None,
    now: datetime | None = None,
    limit: int = BATCH_SIZE,
) -> Claim:
    """Lock up to *limit* due rows, settle them and render their mails; the caller commits, then sends.

    Without *ids*: the rows with ``email_due_at <= now``. With *ids* (the
    immediate hand-off): those rows while any mail is pending, whatever the
    clock says, since the writer already found them due. The rows are locked
    with ``FOR UPDATE SKIP LOCKED`` (a row another run holds is left to it),
    and every row taken is settled: ``email_due_at`` cleared,
    ``emailed_event_count`` set to ``event_count``. A row whose mail cannot be
    built or rendered is logged and settled too, so it never blocks the sweep.
    """
    now = now or utcnow()
    stmt = select(Notification).where(Notification.email_due_at.is_not(None))
    if ids is not None:
        id_list = sorted({int(i) for i in ids})
        if not id_list:
            return Claim()
        stmt = stmt.where(id_in(Notification.id, id_list))
    else:
        stmt = stmt.where(Notification.email_due_at <= now)
    stmt = (
        stmt.order_by(Notification.email_due_at, Notification.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    claim = Claim(selected=len(rows))
    if not rows:
        return claim

    mails: dict[int, tuple[str, str | None, IssueMail | ChatMail]] = {}
    mails |= await build_mails(session, rows, now=now)
    mails |= await build_chat_mails(session, [r for r in rows if r.conversation_id is not None and wants_mail(r)])
    for row in rows:
        found = mails.get(row.id)
        if found is None:
            continue
        to_email, language, mail = found
        try:
            with recipient_locale(language):
                payload = build_payload(mail) if isinstance(mail, IssueMail) else mail.payload()
        except Exception:  # one row that cannot be rendered must not hold back the others
            logger.exception("Could not render the notification mail of row %s; it is skipped", row.id)
            continue
        claim.outgoing.append(Outgoing(row.id, to_email, payload, row.emailed_event_count, row.event_count))
    await session.execute(
        update(Notification)
        .where(id_in(Notification.id, [row.id for row in rows]))
        .values(email_due_at=None, emailed_event_count=Notification.event_count)
        .execution_options(synchronize_session="fetch")
    )
    return claim


def send(outgoing: Sequence[Outgoing]) -> tuple[int, list[Outgoing]]:
    """Queue each mail with the e-mail channel; returns ``(queued, not queued because the broker is down)``.

    A mail the channel refuses for another reason is logged and dropped; when
    the broker cannot be reached the rest is returned, to be put back.
    """
    if not outgoing:
        return 0, []
    channel = _email_channel()
    sent = 0
    for index, mail in enumerate(outgoing):
        try:
            channel.dispatch(mail.payload, {"email": mail.to_email})
        except Exception as exc:  # noqa: BLE001 - a single refusal must not block the rest of the batch
            if broker_down(exc):
                logger.warning(
                    "Broker unreachable (%s): %d notification mail(s) stay due",
                    type(exc).__name__,
                    len(outgoing) - index,
                )
                return sent, list(outgoing[index:])
            logger.error(
                "Could not queue the notification mail of row %s (%s); it is skipped",
                mail.row_id,
                type(exc).__name__,
            )
            continue
        sent += 1
    return sent, []


async def release(session: AsyncSession, unsent: Sequence[Outgoing], now: datetime) -> None:
    """Make the rows of *unsent* due again, unless another run has mailed them since; the caller commits."""
    for mail in unsent:
        await session.execute(
            update(Notification)
            .where(Notification.id == mail.row_id, Notification.emailed_event_count == mail.settled_at)
            .values(
                email_due_at=func.least(Notification.email_due_at, now),
                emailed_event_count=mail.emailed_before,
            )
            .execution_options(synchronize_session=False)
        )


async def deliver_due(
    session: AsyncSession,
    *,
    ids: Iterable[int] | None = None,
    now: datetime | None = None,
    limit: int = BATCH_SIZE,
) -> Delivery:
    """Claim one batch (:func:`claim_due`), commit, then queue its mails; commits itself.

    The row locks last only while the batch is built and settled, not while
    the mails go to the broker. A mail that cannot be queued because the
    broker is down is put back as due (:func:`release`) for the next sweep.
    """
    now = now or utcnow()
    claim = await claim_due(session, ids=ids, now=now, limit=limit)
    await session.commit()
    sent, unsent = send(claim.outgoing)
    if unsent:
        await release(session, unsent, now)
        await session.commit()
    return Delivery(selected=claim.selected, sent=sent, stopped=bool(unsent))


async def sweep(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    batch_size: int = BATCH_SIZE,
    max_batches: int = MAX_BATCHES,
    budget_seconds: float = SWEEP_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Deliver every due row, batch after batch; returns the number of mails queued.

    Stops when a batch comes back short, the broker is down, *max_batches*
    have run or *budget_seconds* have passed (the run must end before its
    beat lock expires). Each batch starts from a clean session: nothing
    loaded for an earlier batch (an issue, a journal, a user, a role) is
    reused, so a change made meanwhile is respected.
    """
    started = clock()
    sent = 0
    for _ in range(max_batches):
        result = await deliver_due(session, now=now, limit=batch_size)
        sent += result.sent
        session.expunge_all()
        clear_role_cache(session)
        if result.stopped or result.selected < batch_size or clock() - started >= budget_seconds:
            break
    return sent


# ---------------------------------------------------------------------------
# Building the mails of a batch
# ---------------------------------------------------------------------------


def _new_events(row: Notification) -> tuple[int, list[dict[str, Any]]]:
    """The number of events not mailed yet, and those of them the row still keeps (oldest first)."""
    count = row.event_count - row.emailed_event_count
    if count <= 0:
        return 0, []
    events = [e for e in (row.data or {}).get("events") or [] if isinstance(e, dict)]
    return count, events[-count:]


def _at(value: object, fallback: datetime) -> datetime:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return fallback
    return fallback


def _journal_ids(events: Iterable[dict[str, Any]]) -> set[int]:
    return {int(e["journal_id"]) for e in events if e.get("journal_id") is not None}


def _actor_ids(events: Iterable[dict[str, Any]]) -> list[int]:
    return [int(e["actor_id"]) for e in events if e.get("actor_id") is not None]


async def build_mails(
    session: AsyncSession, rows: Sequence[Notification], *, now: datetime | None = None
) -> dict[int, tuple[str, str | None, IssueMail]]:
    """``{row id: (address, language, mail)}`` for the rows of *rows* that should be mailed now.

    A row is left out when it no longer wants mail (:func:`wants_mail`), has
    no new event, or its recipient cannot be mailed, can no longer see the
    issue or switched e-mail off for the row's category since it was written.
    Everything is loaded fresh (``populate_existing``) and in batches: the
    number of queries grows with the recipients and projects of the batch,
    not with its rows. A row whose mail cannot be put together is logged and
    left out.
    """
    todo: list[_PendingMail] = []
    for row in rows:
        if row.issue_id is None or not wants_mail(row):
            continue
        count, events = _new_events(row)
        if count:
            todo.append((row, count, events))
    if not todo:
        return {}

    users = {
        u.id: u
        for u in (
            await session.execute(
                select(User)
                .where(id_in(User.id, {r.user_id for r, _, _ in todo}))
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    todo = [t for t in todo if (u := users.get(t[0].user_id)) is not None and can_be_mailed(u)]
    if not todo:
        return {}

    issues: dict[int, tuple[Issue, Project]] = {
        issue.id: (issue, project)
        for issue, project in (
            await session.execute(
                select(Issue, Project)
                .join(Project, Project.id == Issue.project_id)
                .where(id_in(Issue.id, {r.issue_id for r, _, _ in todo}))
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    clear_role_cache(session)
    keep = await _still_qualify(session, [row for row, _, _ in todo], issues)
    todo = [t for t in todo if t[0].id in keep]
    if not todo:
        return {}

    journals, files = await _journals_and_files(session, _journal_ids(e for _, _, events in todo for e in events))
    actor_names = await _visible_actor_names(
        session, {uid: users[uid] for uid in {r.user_id for r, _, _ in todo}}, todo
    )
    private_ok = await _private_note_readers(session, users, issues, todo, journals)

    at = now or utcnow()
    candidates = _projects_by_recipient(todo, issues)
    reply = await _reply_delivery(session, users, candidates, at)
    mirrors = await _mirror_origins(session, {row.issue_id for row, _, events in todo if _about_creation(row, events)})
    assembly = _MailAssembly(journals, files, private_ok, reply, at, mirrors)

    out: dict[int, tuple[str, str | None, IssueMail]] = {}
    for row, count, events in todo:
        try:
            issue, _ = issues[row.issue_id]  # type: ignore[index]
            user = users[row.user_id]
            actors = actor_names.get(user.id, {})
            mail = _assemble((row, count, events), user, issue, actors, assembly)
            assembly.add_reply_token(mail, user, events)
            out[row.id] = (user.email, user.language, mail)
        except Exception:  # one bad row must not hold back the others
            logger.exception("Could not build the notification mail of row %s; it is skipped", row.id)
    return out


_PendingMail = tuple[Notification, int, list[dict[str, Any]]]
_ProjectsByRecipient = dict[int, dict[int, Project]]


@dataclass(slots=True)
class _ReplyDelivery:
    settings: ReplyTokenSettings
    allowed: set[tuple[int, int]]


@dataclass(slots=True)
class _MailAssembly:
    journals: dict[int, Journal]
    files: dict[int, list[str]]
    private_ok: set[tuple[int, int]]
    reply: _ReplyDelivery | None
    now: datetime
    mirrors: dict[int, tuple[str, str, str]] = field(default_factory=dict)

    def add_reply_token(self, mail: IssueMail, user: User, events: list[dict[str, Any]]) -> None:
        if self.reply is None or (user.id, mail.project_id) not in self.reply.allowed:
            return
        if _contains_private_note(events, self.journals):
            return
        first = mail.first_comment
        journal_id = (first.journal_id or 0) if first is not None else 0
        mail.reply_token = issue_reply_token(
            user.id,
            mail.issue_id,
            journal_id,
            user.mail_reply_epoch,
            self.now.astimezone(UTC).date(),
            self.reply.settings.keys,
        )
        mail.reply_address_template = self.reply.settings.address_template


async def _mirror_origins(session: AsyncSession, issue_ids: set[int | None]) -> dict[int, tuple[str, str, str]]:
    """``{issue id: (provider label, reporter login, link)}`` of the mirrored issues among *issue_ids*: one query."""
    ids = {i for i in issue_ids if i is not None}
    if not ids:
        return {}
    from specivo.services.issue_mirror.links import origins_for_mail

    return await origins_for_mail(session, ids)


def _contains_private_note(events: list[dict[str, Any]], journals: dict[int, Journal]) -> bool:
    # Check before redaction so a private note never enables replies, even when its text was left out.
    return any(journals[jid].is_private for jid in _journal_ids(events) if jid in journals)


def _projects_by_recipient(
    todo: Sequence[_PendingMail], issues: dict[int, tuple[Issue, Project]]
) -> _ProjectsByRecipient:
    projects: _ProjectsByRecipient = defaultdict(dict)
    for row, _, _ in todo:
        project = issues[row.issue_id][1]  # type: ignore[index]
        projects[row.user_id][project.id] = project
    return projects


async def _reply_delivery(
    session: AsyncSession, users: dict[int, User], candidates: _ProjectsByRecipient, now: datetime
) -> _ReplyDelivery | None:
    try:
        settings = await get_reply_token_settings(session)
    except ValueError:
        logger.warning("Invalid reply-token settings; notification mail will be sent without reply addresses")
        return None
    if not settings.enabled or not settings.reply_enabled or not settings.address_template:
        return None

    # The batch equivalent of the comment API's permission check, once per recipient.
    allowed: set[tuple[int, int]] = set()
    for uid, projects in candidates.items():
        user = users[uid]
        if user.locked_until is not None and user.locked_until > now:
            continue
        enabled = [project for project in projects.values() if settings.project_enabled(project.settings)]
        if enabled:
            permitted = await projects_granting(session, user, enabled, Permission.ADD_ISSUE_NOTES)
            allowed.update((uid, pid) for pid in permitted)
    return _ReplyDelivery(settings, allowed)


def _assemble(
    pending: _PendingMail, user: User, issue: Issue, actors: dict[int, str], assembly: _MailAssembly
) -> IssueMail:
    row, count, events = pending
    reads_private = (user.id, issue.project_id) in assembly.private_ok
    mail_events = [
        _mail_event(row, issue, user, event, actors, assembly, private_ok=reads_private) for event in events
    ] or [MailEvent(actor_name=None, occurred_at=row.last_event_at)]
    newest_first = list(dict.fromkeys(reversed(_actor_ids(events))))
    return IssueMail(
        kind=row.kind,
        reason=row.reason,
        to_email=user.email,
        timezone=user.timezone,
        issue_id=issue.id,
        issue_key=issue.display_key,
        issue_subject=issue.subject,
        project_id=issue.project_id,
        actor_id=row.actor_id,
        events=mail_events,
        event_count=count,
        actor_names=[actors[i] for i in newest_first if i in actors],
        hidden_actors=sum(1 for i in newest_first if i not in actors),
        mirror=assembly.mirrors.get(issue.id) if _about_creation(row, events) else None,
    )


def _about_creation(row: Notification, events: list[dict[str, Any]]) -> bool:
    """Whether the mail tells of the issue's creation: a new issue, or an event without a journal.

    Creating an issue writes no journal, so the assignee's assignment at
    creation is one; a later change has its journal. A mirrored issue's
    mail of its creation names where it came from and who opened it there.
    """
    return row.kind == NotificationKind.NEW_ISSUE or any(event.get("journal_id") is None for event in events)


async def _still_qualify(
    session: AsyncSession, rows: Sequence[Notification], issues: dict[int, tuple[Issue, Project]]
) -> set[int]:
    """Ids of *rows* whose recipient may still see the issue and still has e-mail on for the category.

    One visibility check for the whole batch (``IssueService.visible_pairs``),
    one preference lookup per project (``resolve_channels``: the project's
    rows, else the global ones, else the defaults).
    """
    from specivo.services.issue_service import IssueService
    from specivo.services.notification_preferences import resolve_channels

    rows = [r for r in rows if r.issue_id in issues]
    can_see = await IssueService().visible_pairs(session, [(issues[r.issue_id][0], r.user_id) for r in rows])  # type: ignore[index]
    visible = [r for r in rows if (r.issue_id, r.user_id) in can_see]

    by_project: dict[int, set[tuple[int, str]]] = defaultdict(set)
    for row in visible:
        by_project[issues[row.issue_id][0].project_id].add((row.user_id, category_for(row.kind, row.reason)))  # type: ignore[index]
    email_on: set[tuple[int, int, str]] = set()
    for project_id, pairs in by_project.items():
        channels = await resolve_channels(session, project_id, pairs)
        email_on.update((project_id, uid, cat) for (uid, cat), (_in_app, email) in channels.items() if email)
    return {
        r.id
        for r in visible
        if (issues[r.issue_id][0].project_id, r.user_id, category_for(r.kind, r.reason)) in email_on  # type: ignore[index]
    }


async def _journals_and_files(
    session: AsyncSession, journal_ids: set[int]
) -> tuple[dict[int, Journal], dict[int, list[str]]]:
    """The journals by id, and the names of the files each records (the issue history's attachment entries)."""
    files: dict[int, list[str]] = defaultdict(list)
    if not journal_ids:
        return {}, files
    journals = {
        j.id: j
        for j in (
            await session.execute(
                select(Journal).where(id_in(Journal.id, journal_ids)).execution_options(populate_existing=True)
            )
        ).scalars()
    }
    details = await session.execute(
        select(JournalDetail.journal_id, JournalDetail.new_value)
        .where(id_in(JournalDetail.journal_id, journal_ids), JournalDetail.property == _ATTACHMENT)
        .order_by(JournalDetail.id)
    )
    for journal_id, name in details.all():
        if name and name not in files[journal_id]:
            files[journal_id].append(name)
    return journals, files


def _mail_event(
    row: Notification,
    issue: Issue,
    reader: User,
    event: dict[str, Any],
    actors: dict[int, str],
    assembly: _MailAssembly,
    *,
    private_ok: bool,
) -> MailEvent:
    actor_id = event.get("actor_id")
    journal_id = event.get("journal_id")
    journal = assembly.journals.get(int(journal_id)) if journal_id is not None else None
    if journal is not None and (
        journal.issue_id != issue.id or (journal.is_private and journal.user_id != reader.id and not private_ok)
    ):
        journal = None
    # A comment, or a mention in a comment (not one in a description).
    with_comment = journal is not None and (
        row.kind == NotificationKind.COMMENT or (row.kind == NotificationKind.MENTION and bool(journal.notes))
    )
    return MailEvent(
        actor_name=actors.get(int(actor_id)) if actor_id is not None else None,
        occurred_at=_at(event.get("at"), row.last_event_at),
        journal_id=journal.id if with_comment and journal is not None else None,
        comment_text=(journal.notes or "") if with_comment and journal is not None else None,
        attachment_names=list(assembly.files.get(journal.id, [])) if with_comment and journal is not None else [],
    )


async def _visible_actor_names(
    session: AsyncSession,
    recipients: dict[int, User],
    todo: Sequence[_PendingMail],
) -> dict[int, dict[int, str]]:
    """``{recipient id: {actor id: name}}`` for the actors each recipient may list; the others are "Someone".

    One query for all recipients who may list every user, and one for each
    of the others (their reachable projects differ): per recipient, never
    per row.
    """
    from specivo.services.user_listing import sees_all_users, visible_users_clause

    wanted: dict[int, set[int]] = defaultdict(set)
    for row, _count, events in todo:
        wanted[row.user_id].update(_actor_ids(events))
    out: dict[int, dict[int, str]] = {}
    everyone: list[int] = []
    for uid, actor_ids in wanted.items():
        if not actor_ids:
            continue
        reader = recipients[uid]
        if await sees_all_users(session, reader):
            everyone.append(uid)
            continue
        clause = await visible_users_clause(session, reader)
        stmt = select(User.id, User.display_name).where(User.id.in_(actor_ids))
        if clause is not None:
            stmt = stmt.where(clause)
        out[uid] = {int(i): name for i, name in (await session.execute(stmt)).all()}
    if everyone:
        all_ids = set().union(*(wanted[uid] for uid in everyone))
        names = {
            int(i): name
            for i, name in (await session.execute(select(User.id, User.display_name).where(User.id.in_(all_ids)))).all()
        }
        for uid in everyone:
            out[uid] = {i: names[i] for i in wanted[uid] if i in names}
    return out


async def _private_note_readers(
    session: AsyncSession,
    users: dict[int, User],
    issues: dict[int, tuple[Issue, Project]],
    todo: Sequence[_PendingMail],
    journals: dict[int, Journal],
) -> set[tuple[int, int]]:
    """``(user id, project id)`` where the recipient may read private notes; only asked where one is in the mail.

    One ``projects_granting`` call per recipient with such a note, for all of
    their projects in the batch.
    """
    wanted: dict[int, dict[int, Project]] = defaultdict(dict)
    for row, _count, events in todo:
        for journal_id in _journal_ids(events):
            journal = journals.get(journal_id)
            if journal is not None and journal.is_private and journal.user_id != row.user_id:
                project = issues[row.issue_id][1]  # type: ignore[index]
                wanted[row.user_id][project.id] = project
    granted: set[tuple[int, int]] = set()
    for uid, projects in wanted.items():
        allowed = await projects_granting(session, users[uid], projects.values(), Permission.VIEW_PRIVATE_NOTES)
        granted.update((uid, pid) for pid in allowed)
    return granted


# ---------------------------------------------------------------------------
# Immediate hand-off after commit
# ---------------------------------------------------------------------------


def queue_due(session: AsyncSession | Session, notification_ids: Iterable[int]) -> None:
    """Mail the rows *notification_ids* once the outermost transaction of *session* commits.

    Dropped on rollback (or the part queued inside a rolled-back savepoint).
    """
    ids = [int(i) for i in notification_ids]
    if ids:
        _pending.extend(session, ids)


def hand_off(notification_ids: Sequence[int]) -> None:
    """Queue ``deliver_notification_emails`` for *notification_ids*. Never raises: the sweeper is the safety net."""
    try:
        from specivo.tasks.notifications import deliver_notification_emails

        deliver_notification_emails.delay(list(notification_ids))
    except Exception as exc:  # noqa: BLE001 - a dead broker must not fail the write; the sweeper sends them
        logger.warning(
            "Could not queue %d notification mail(s) (%s); the sweeper sends them",
            len(notification_ids),
            type(exc).__name__,
        )


def _submit_hand_off(notification_ids: list[int]) -> None:
    """Run :func:`hand_off` on a worker thread: publishing to the broker must not block the event loop."""
    with _inflight_lock:
        future = _executor.submit(hand_off, notification_ids)
        _inflight.add(future)
    future.add_done_callback(_forget)


def _forget(future: Future[None]) -> None:
    with _inflight_lock:
        _inflight.discard(future)


def wait_for_hand_offs(timeout: float = HAND_OFF_WAIT_SECONDS) -> None:
    """Wait for hand-offs still running (tests, and a process about to stop)."""
    with _inflight_lock:
        pending = list(_inflight)
    if pending:
        wait(pending, timeout=timeout)


def _hand_off_committed(notification_ids: list[int]) -> None:
    _submit_hand_off(sorted(set(notification_ids)))


#: Rows due now written by the transaction, handed off once the outermost transaction commits.
_pending: AfterCommitQueue[int] = AfterCommitQueue(_PENDING_KEY, _hand_off_committed)
