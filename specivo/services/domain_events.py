"""Domain events: the one place an issue change fans out to webhooks, notifications and live events.

The services call one function here where they change an issue, so every
writer (web UI, REST, MCP, Celery tasks, repository hooks, recurring
generation) produces the same side effects:

==========================  ===================================================
Function                    Called from
==========================  ===================================================
:func:`issue_created`       ``IssueService.create``
:func:`issue_updated`       ``IssueService.update_with_journal``,
                            ``SprintService.complete_sprint`` (issues moved on)
:func:`issue_commented`     ``JournalService.add_comment``
:func:`issue_deleted`       ``IssueService.delete``, before the delete
:func:`issue_moved`         ``IssueService.move``
:func:`issue_history_added` ``JournalService`` when it records a relation or a
                            file in the history (live event only)
:func:`meeting_created`     ``MeetingService.create``
:func:`meeting_updated`     ``MeetingService.update``,
                            ``MeetingService.replace_participants``
:func:`meeting_deleted`     ``MeetingService.delete``, before the delete
:func:`transcript_imported` ``TranscriptService.import_``
==========================  ===================================================

Meetings have no webhooks yet. Their notifications go to user participants
(:mod:`specivo.services.meeting_notifications`), and their live events,
carrying ids only, to the user topics of the meeting's readers
(``meeting_visibility.reader_ids``) before and after the change: the project
topic's grant is ``view_issues``, which says nothing about who may open a
meeting.

Each issue function does three things, in this order:

1. calls the existing webhook emit function in
   :mod:`specivo.services.webhook_events` (payloads and behaviour unchanged;
   a move and a relation or file history entry never had a webhook event and
   still have none);
2. calls :func:`write_notifications` with an :class:`IssueEvent`, in the same
   transaction: the notification writer
   (:mod:`specivo.services.notification_writer`) writes the rows;
3. queues the live event(s) with :func:`specivo.realtime.publisher.publish`,
   sent after the outermost commit.

Live events are thin: ids and field names, never a subject, text or a user
name. Each carries an :class:`~specivo.realtime.events.Audience` built from
the issue as it is after the change and, for an update or a move, as it was
before (:class:`IssueSnapshot`), so a user who just lost sight of the issue
still gets the signal to refetch.

A session with ``webhook_events.SUPPRESS_KEY`` set (the import pipeline)
emits nothing at all.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.session_hooks import session_hook
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import Audience, LiveEvent, issue_topic, project_topic, user_topic
from specivo.realtime.publisher import publish
from specivo.services import webhook_events
from specivo.services.webhook_events import SUPPRESS_KEY

logger = logging.getLogger(__name__)

#: ``session.info`` key: journal id -> queued ``issue.updated`` payload (None for other events), for this transaction.
_ANNOUNCED_KEY = "domain_events_announced_journals"

#: ``JournalDetail.property`` of a plain issue attribute; its ``prop_key`` is the field name.
_ATTR = "attr"

EventKind = Literal["created", "updated", "commented", "deleted", "moved"]
#: ``(property, prop_key, old_value, new_value)`` of one journal detail.
Change = tuple[str, str, str | None, str | None]


@dataclass(frozen=True, slots=True)
class IssueSnapshot:
    """The fields of an issue that decide who sees it and which board lane it is in, taken before a change.

    ``description`` is the full text before the change, for the notification
    writer to find mentions added by an edit (the journal detail is cut at
    500 characters). It never goes into a live event or a webhook payload.
    """

    project_id: int
    is_private: bool
    author_id: int | None
    assigned_to_id: int | None
    status_id: int | None
    sprint_id: int | None
    on_behalf_of_id: int | None = None
    description: str | None = field(default=None, repr=False, compare=False)

    @classmethod
    def of(cls, issue: Issue) -> IssueSnapshot:
        return cls(
            project_id=issue.project_id,
            is_private=bool(issue.is_private),
            author_id=issue.author_id,
            assigned_to_id=issue.assigned_to_id,
            on_behalf_of_id=issue.on_behalf_of_id,
            status_id=issue.status_id,
            sprint_id=issue.sprint_id,
            description=issue.description,
        )


@dataclass(frozen=True, slots=True)
class IssueEvent:
    """What the notification writer receives for one domain event.

    * ``kind``: ``created``, ``updated``, ``commented``, ``deleted`` or ``moved``.
    * ``issue``: the issue after the change (for ``deleted``: before the delete,
      still in the session).
    * ``actor``: who made the change; None when nobody is known.
    * ``journal``: the history entry of the change (``updated``, ``commented``,
      ``moved``).
    * ``before``: the issue before the change (``updated``, ``moved``).
    * ``changes``: the journal details of ``updated``, as
      ``(property, prop_key, old, new)`` with raw ids, in recording order.
    * ``mentioned_user_ids``: active users named with ``@login`` in a comment,
      without the actor (``commented``).
    * ``direct_recipient_ids``: people told about a new issue by name
      (``created``: the notify list and the default assignee of issue
      mirroring), past the agent-activity filter; each is still checked for
      whether they may see it.
    """

    kind: EventKind
    issue: Issue
    actor: User | None
    journal: Journal | None = None
    before: IssueSnapshot | None = None
    changes: tuple[Change, ...] = ()
    mentioned_user_ids: tuple[int, ...] = field(default=())
    direct_recipient_ids: tuple[int, ...] = field(default=())


async def write_notifications(session: AsyncSession, event: IssueEvent) -> None:
    """Write the notification rows for *event* in the caller's transaction.

    The hook of the notification writer
    (:func:`specivo.services.notification_writer.write_for_event`): it runs
    inside the transaction of the change, after the webhook rows and before
    the live event is queued, for every writer. It never raises: a problem
    with a recipient is logged and does not fail the change.
    """
    from specivo.services.notification_writer import write_for_event  # it imports the services that import this

    await write_for_event(session, event)


# ---------------------------------------------------------------------------
# Emit points
# ---------------------------------------------------------------------------


async def issue_created(
    session: AsyncSession, issue: Issue, actor: User | None, *, notify_user_ids: Sequence[int] = ()
) -> None:
    """``issue.created`` on the project topic; *notify_user_ids* are told about it directly."""
    if is_suppressed(session):
        return
    await webhook_events.emit_issue_created(session, issue, actor)
    await write_notifications(
        session, IssueEvent("created", issue, actor, direct_recipient_ids=tuple(dict.fromkeys(notify_user_ids)))
    )
    publish(
        session,
        LiveEvent(
            MessageType.ISSUE_CREATED,
            topics=(project_topic(issue.project_id),),
            payload={
                "issue_id": issue.id,
                "issue_ref": issue.display_key,
                "status_id": issue.status_id,
                "sprint_id": issue.sprint_id,
                "actor_id": _actor_id(actor),
            },
            audience=_audience(issue),
        ),
    )


async def issue_updated(
    session: AsyncSession,
    issue: Issue,
    journal: Journal,
    actor: User | None,
    before: IssueSnapshot,
    changes: Sequence[Change],
) -> None:
    """``issue.updated`` on the project and the issue topic.

    *before* is the issue as it was before the update (its ``description``,
    the full old text, is for the notification writer only); *changes* are the
    details the journal recorded (``JournalService.record_change_with_details``
    returns them, so nothing is read back). ``changed`` lists the journal's
    field names (``status_id``, ``assigned_to_id``, ...); a file recorded in
    the same entry later in the transaction adds ``attachment``
    (:func:`issue_history_added`). ``status`` and ``sprint`` carry ``from``
    and ``to`` when they changed.
    """
    if is_suppressed(session):
        return
    await webhook_events.emit_issue_updated(session, issue, journal, actor, was_private=before.is_private)
    changes = tuple(changes)
    await write_notifications(session, IssueEvent("updated", issue, actor, journal, before, changes))
    payload: dict[str, Any] = {
        "issue_id": issue.id,
        "issue_ref": issue.display_key,
        "journal_id": journal.id,
        "changed": changed_fields(changes),
        "actor_id": _actor_id(actor),
    }
    if before.status_id != issue.status_id:
        payload["status"] = {"from": before.status_id, "to": issue.status_id}
    if before.sprint_id != issue.sprint_id:
        payload["sprint"] = {"from": before.sprint_id, "to": issue.sprint_id}
    _announce(session, journal, payload)
    publish(
        session,
        LiveEvent(
            MessageType.ISSUE_UPDATED,
            topics=(project_topic(issue.project_id), issue_topic(issue.id)),
            payload=payload,
            audience=_audience(issue, before),
        ),
    )


async def issue_commented(
    session: AsyncSession,
    issue: Issue,
    journal: Journal,
    actor: User,
    mentioned_user_ids: Iterable[int] = (),
) -> None:
    """``issue.commented`` on the issue topic only: boards and lists do not show comments.

    A private note sets ``private_note`` and ``note_author_id`` in the
    audience, so only readers of private notes and the note's author get it.
    """
    if is_suppressed(session):
        return
    await webhook_events.emit_issue_commented(session, issue, journal, actor)
    mentioned = tuple(dict.fromkeys(int(uid) for uid in mentioned_user_ids))
    await write_notifications(session, IssueEvent("commented", issue, actor, journal, mentioned_user_ids=mentioned))
    _announce(session, journal)
    publish(
        session,
        LiveEvent(
            MessageType.ISSUE_COMMENTED,
            topics=(issue_topic(issue.id),),
            payload={
                "issue_id": issue.id,
                "issue_ref": issue.display_key,
                "journal_id": journal.id,
                "actor_id": _actor_id(actor),
            },
            audience=_audience(issue, private_note=bool(journal.is_private), note_author_id=journal.user_id),
        ),
    )


async def issue_deleted(session: AsyncSession, issue: Issue, actor: User | None) -> None:
    """``issue.deleted`` on the project and the issue topic. Call before the delete."""
    if is_suppressed(session):
        return
    await webhook_events.emit_issue_deleted(session, issue, actor)
    await write_notifications(session, IssueEvent("deleted", issue, actor))
    publish(
        session,
        LiveEvent(
            MessageType.ISSUE_DELETED,
            topics=(project_topic(issue.project_id), issue_topic(issue.id)),
            payload={"issue_id": issue.id, "issue_ref": issue.display_key, "actor_id": _actor_id(actor)},
            audience=_audience(issue),
        ),
    )


async def issue_moved(
    session: AsyncSession, issue: Issue, journal: Journal | None, actor: User | None, before: IssueSnapshot
) -> None:
    """``issue.moved``, published once per project, each with that project's audience.

    The old project's topic gets the event with the old project as audience
    (and the issue's visibility before the move), the new project's topic
    with the new one. Both also carry the issue topic: a subscription to the
    issue holds a grant for one of the two projects, so it receives exactly
    one of them. There is no webhook event for a move.
    """
    if is_suppressed(session):
        return
    await write_notifications(session, IssueEvent("moved", issue, actor, journal, before))
    if journal is not None:
        _announce(session, journal)
    actor_id = _actor_id(actor)
    # Each side learns only what it could already see: the old project neither
    # the new key nor the target project, the new project not where it came from.
    leaving = LiveEvent(
        MessageType.ISSUE_MOVED,
        topics=(project_topic(before.project_id), issue_topic(issue.id)),
        payload={"issue_id": issue.id, "from_project_id": before.project_id, "actor_id": actor_id},
        audience=Audience(
            project_id=before.project_id,
            is_private=before.is_private,
            user_ids=_people(before.assigned_to_id, before.on_behalf_of_id),
            authored_by=_authored_by(before),
        ),
    )
    arriving = LiveEvent(
        MessageType.ISSUE_MOVED,
        topics=(project_topic(issue.project_id), issue_topic(issue.id)),
        payload={
            "issue_id": issue.id,
            "issue_ref": issue.display_key,
            "to_project_id": issue.project_id,
            "actor_id": actor_id,
        },
        audience=_audience(issue),
    )
    publish(session, leaving)
    publish(session, arriving)


async def issue_history_added(
    session: AsyncSession, issue: Issue, journal: Journal, actor: User | None, kind: str
) -> None:
    """``issue.updated`` for a relation or a file recorded in the issue's history (*kind*: the detail property).

    Live event only: these entries never had a webhook event, and the
    notification rules do not notify about them. A history entry that this
    transaction already announced is not announced again: when it was an
    update (files sent with an edit), *kind* is added to that event's
    ``changed``, which is still queued; a comment's files and the second file
    of an upload add nothing.

    A comment's mail names its files from the history entry when it is
    sent, after commit.
    """
    if is_suppressed(session):
        return
    announced: dict[int, dict[str, Any] | None] = session.info.get(_ANNOUNCED_KEY, {})
    if journal.id in announced:
        queued = announced[journal.id]
        if queued is not None and kind not in queued["changed"]:
            queued["changed"].append(kind)
        return
    payload: dict[str, Any] = {
        "issue_id": issue.id,
        "issue_ref": issue.display_key,
        "journal_id": journal.id,
        "changed": [kind],
        "actor_id": _actor_id(actor),
    }
    _announce(session, journal, payload)
    publish(
        session,
        LiveEvent(
            MessageType.ISSUE_UPDATED,
            topics=(project_topic(issue.project_id), issue_topic(issue.id)),
            payload=payload,
            audience=_audience(issue),
        ),
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Meetings
# ---------------------------------------------------------------------------


async def meeting_created(session: AsyncSession, meeting: Meeting, actor: User | None) -> None:
    """``meeting.created`` to the meeting's readers; a notification to each user participant."""
    if is_suppressed(session):
        return
    from specivo.services import meeting_notifications, meeting_participants
    from specivo.services.meeting_visibility import reader_ids

    readers = await reader_ids(session, meeting)
    participants = await meeting_participants.user_ids_of(session, meeting.id)
    await meeting_notifications.notify(session, meeting, actor, {uid: [] for uid in participants}, readers)
    _publish_meeting(session, MessageType.MEETING_CREATED, meeting, actor, readers)


async def meeting_updated(
    session: AsyncSession,
    meeting: Meeting,
    actor: User | None,
    fields: Sequence[str],
    readers_before: Iterable[int],
    added_user_ids: Iterable[int] = (),
) -> None:
    """``meeting.updated`` to the readers before and after; a notification to each user participant.

    *fields* are the names of what changed (``participants`` for the list);
    the people in *added_user_ids* get the "added you" row instead.
    """
    if is_suppressed(session):
        return
    from specivo.services import meeting_notifications, meeting_participants
    from specivo.services.meeting_visibility import reader_ids

    readers = await reader_ids(session, meeting)
    added = set(added_user_ids)
    changes = meeting_notifications.changes_for(fields)
    participants = await meeting_participants.user_ids_of(session, meeting.id)
    by_user = {uid: [] if uid in added else changes for uid in participants}
    await meeting_notifications.notify(session, meeting, actor, by_user, readers)
    _publish_meeting(
        session, MessageType.MEETING_UPDATED, meeting, actor, readers | set(readers_before), changed=list(fields)
    )


async def meeting_media_changed(session: AsyncSession, meeting: Meeting, actor: User | None) -> None:
    """``meeting.updated`` (changed ``media``) to the readers: a recording was uploaded, replaced or deleted.

    A live event only, so open pages show or drop the player; nobody gets a
    notification row for it.
    """
    if is_suppressed(session):
        return
    from specivo.services.meeting_visibility import reader_ids

    readers = await reader_ids(session, meeting)
    _publish_meeting(session, MessageType.MEETING_UPDATED, meeting, actor, readers, changed=["media"])


async def meeting_deleted(session: AsyncSession, meeting: Meeting, actor: User | None, readers: Iterable[int]) -> None:
    """``meeting.deleted`` to the readers it had (taken before the delete)."""
    if is_suppressed(session):
        return
    _publish_meeting(session, MessageType.MEETING_DELETED, meeting, actor, set(readers))


async def transcript_imported(session: AsyncSession, meeting: Meeting, actor: User | None) -> None:
    """``meeting.updated`` (changed ``transcript``) to the readers; a notification to each user participant.

    Carries ids and the field name only: no passage, count or speaker label
    goes into a row or an event.
    """
    await meeting_updated(session, meeting, actor, ["transcript"], ())


async def speakers_mapped(session: AsyncSession, meeting: Meeting, actor: User | None) -> None:
    """``meeting.updated`` (changed ``speakers``) to the readers; no notification, nobody is told by row.

    Ids and the field name only: no label or name goes into the event.
    """
    await _announce_quietly(session, meeting, actor, ["speakers"])


async def transcript_reviewed(session: AsyncSession, meeting: Meeting, actor: User | None, fields: list[str]) -> None:
    """``meeting.updated`` after a transcript edit or verify (*fields*: ``transcript``, ``transcript_status``).

    To the readers only, no notification row: reviewing is not news to the
    participants. Ids and field names only, never passage text.
    """
    await _announce_quietly(session, meeting, actor, fields)


async def _announce_quietly(session: AsyncSession, meeting: Meeting, actor: User | None, fields: list[str]) -> None:
    if is_suppressed(session):
        return
    from specivo.services.meeting_visibility import reader_ids

    _publish_meeting(
        session, MessageType.MEETING_UPDATED, meeting, actor, await reader_ids(session, meeting), changed=fields
    )


def _publish_meeting(
    session: AsyncSession,
    kind: MessageType,
    meeting: Meeting,
    actor: User | None,
    readers: set[int],
    *,
    changed: list[str] | None = None,
) -> None:
    if not readers:
        return
    payload: dict[str, Any] = {
        "meeting_id": meeting.id,
        "project_id": meeting.project_id,
        "number": meeting.number,
        "actor_id": _actor_id(actor),
    }
    if changed is not None:
        payload["changed"] = changed
    publish(session, LiveEvent(kind, topics=tuple(user_topic(uid) for uid in sorted(readers)), payload=payload))


def changed_fields(changes: Sequence[Change]) -> list[str]:
    """Field names for ``changed``: an attribute's name, else the detail kind (``attachment``, ``relation``)."""
    return list(dict.fromkeys(prop_key if prop == _ATTR else prop for prop, prop_key, _old, _new in changes))


def is_suppressed(session: AsyncSession) -> bool:
    """Whether *session* emits no domain events (the import pipeline sets ``SUPPRESS_KEY``)."""
    return bool(session.info.get(SUPPRESS_KEY))


def _actor_id(actor: User | None) -> int | None:
    return actor.id if actor is not None else None


def _people(*user_ids: int | None) -> tuple[int, ...]:
    return tuple(uid for uid in user_ids if uid is not None)


def _authored_by(issue: Issue | IssueSnapshot) -> tuple[int, int | None] | None:
    """``(author id, on_behalf_of_id)`` for an audience; the hub decides per reader whether the author's own counts."""
    return None if issue.author_id is None else (issue.author_id, issue.on_behalf_of_id)


def _audience(
    issue: Issue,
    before: IssueSnapshot | None = None,
    *,
    private_note: bool = False,
    note_author_id: int | None = None,
) -> Audience:
    return Audience(
        project_id=issue.project_id,
        is_private=bool(issue.is_private),
        was_private=None if before is None else before.is_private,
        user_ids=_people(issue.assigned_to_id, issue.on_behalf_of_id),
        was_user_ids=None if before is None else _people(before.assigned_to_id, before.on_behalf_of_id),
        authored_by=_authored_by(issue),
        was_authored_by=None if before is None else _authored_by(before),
        private_note=private_note,
        note_author_id=note_author_id if private_note else None,
    )


def _announce(session: AsyncSession, journal: Journal, payload: dict[str, Any] | None = None) -> None:
    """Remember that *journal* was announced in this transaction, with its queued ``issue.updated`` payload if any."""
    session.info.setdefault(_ANNOUNCED_KEY, {})[journal.id] = payload


@session_hook("after_transaction_end")
def _forget_announced(session: Session, transaction: Any) -> None:
    # The set only guards one transaction: a later one may add files to an
    # entry announced earlier, and that is news again.
    if transaction.parent is None:
        session.info.pop(_ANNOUNCED_KEY, None)
