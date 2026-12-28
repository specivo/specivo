"""Notification models: in-app notifications, preferences, and channel configs.

A notification row stores structure, never text: what happened (``kind``),
why this user sees it (``reason``), typed links to the issue (or the meeting
of a ``meeting`` row, the chat of a ``conversation`` row), the latest
history entry and the latest actor, and a small JSON document with the
events merged into the row. The sentence a reader sees is rendered when the
row is read, in the reader's language and under the reader's current
permissions (:mod:`specivo.services.notification_render`).

Rows for one user, issue and kind merge while they are unread and not done:
``group_key`` is ``<kind>:issue:<issue_id>`` and a unique partial index on
``(user_id, group_key) WHERE read_at IS NULL AND done_at IS NULL`` is both the
merge target and the unread count index.

``data`` holds:

* ``events``: at most :data:`MAX_EVENTS` entries, oldest first,
  ``{"journal_id", "actor_id", "at", "changes"}``, plus ``cascade_issues``
  when the event stands for several issues updated at once (a scheduling
  cascade, ``notification_writer.batched``); ``changes`` entries are
  ``{"field", "old", "new"}`` with raw ids, as ``journal_details`` stores them
  (see :func:`change_entry`: free text fields keep no values);
* ``actor_ids``: at most :data:`MAX_ACTORS` distinct actors, newest first;
* ``requests``: for a ``conversation`` row, the ids of the chat's requests it
  is about; one that waits no more leaves, and the last one takes the row
  to done (``chat_request_notifications.settle``);
* ``assigned``: for a ``conversation`` row, those that were assigned to the
  reader and still need something; they leave in the same way;
* ``subject``: for a ``system`` row about something other than an issue or a
  meeting, ``{"type", "id"}`` (a recurring pattern whose authorship moved
  away from the reader); the row merges only with rows about the same one.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin


class NotificationKind(StrEnum):
    """What happened. Drives the icon, the filter and the preference category."""

    MENTION = "mention"
    ASSIGNMENT = "assignment"
    # A new issue the user was named to hear about (the notify list of issue mirroring).
    NEW_ISSUE = "new_issue"
    COMMENT = "comment"
    STATUS_CHANGE = "status_change"
    ISSUE_CHANGE = "issue_change"
    # A meeting the user takes part in was created, changed, or they were added to it.
    MEETING = "meeting"
    # Client requests of a chat the user may open: they wait too long, or were assigned to the user.
    CONVERSATION = "conversation"
    # Without an issue or a meeting: about nothing, or about a ``data["subject"]`` (a recurring
    # pattern taken over from the reader). The only kind that may have no project.
    SYSTEM = "system"


class NotificationReason(StrEnum):
    """Why this user sees the notification, strongest first."""

    MENTIONED = "mentioned"
    ASSIGNED = "assigned"
    # On the notify list of the repository whose issue was mirrored.
    MIRRORED = "mirrored"
    REPLY = "reply"
    AUTHOR = "author"
    WATCHING = "watching"
    PARTICIPANT = "participant"
    # Requests of a chat that waited twice their time: to those who manage conversations in the project.
    REQUEST_ESCALATED = "request_escalated"
    # Requests of a chat that are due: to the people responsible.
    REQUEST_OVERDUE = "request_overdue"
    # Requests of a chat that somebody assigned to the user.
    REQUEST_ASSIGNED = "request_assigned"
    # An instance alert every active administrator gets (incoming mail health).
    ADMINISTRATOR = "administrator"


class NotificationCategory(StrEnum):
    """The unit of notification preferences."""

    DIRECT = "direct"
    COMMENTS = "comments"
    CHANGES = "changes"
    SYSTEM = "system"


#: Kinds in the order of their precedence for one user and one event.
KINDS: tuple[str, ...] = tuple(k.value for k in NotificationKind)
#: Reasons, strongest first: a user who qualifies twice gets the first.
REASONS: tuple[str, ...] = tuple(r.value for r in NotificationReason)
CATEGORIES: tuple[str, ...] = tuple(c.value for c in NotificationCategory)

#: ``data`` keys with ids of a chat's requests; merged rows keep those of both.
REQUEST_KEYS: tuple[str, ...] = ("requests", "assigned")

_KIND_CATEGORY: dict[str, NotificationCategory] = {
    NotificationKind.MENTION: NotificationCategory.DIRECT,
    NotificationKind.ASSIGNMENT: NotificationCategory.DIRECT,
    NotificationKind.NEW_ISSUE: NotificationCategory.DIRECT,
    NotificationKind.COMMENT: NotificationCategory.COMMENTS,
    NotificationKind.STATUS_CHANGE: NotificationCategory.CHANGES,
    NotificationKind.ISSUE_CHANGE: NotificationCategory.CHANGES,
    NotificationKind.MEETING: NotificationCategory.DIRECT,
    NotificationKind.CONVERSATION: NotificationCategory.DIRECT,
    NotificationKind.SYSTEM: NotificationCategory.SYSTEM,
}


def category_for(kind: str, reason: str | None = None) -> NotificationCategory:
    """The preference category of a notification: a comment that replies to the user is direct."""
    if kind == NotificationKind.COMMENT and reason == NotificationReason.REPLY:
        return NotificationCategory.DIRECT
    try:
        return _KIND_CATEGORY[kind]
    except KeyError:
        raise ValueError(f"unknown notification kind {kind!r}") from None


#: ``data.events`` keeps this many entries; ``event_count`` keeps counting.
MAX_EVENTS = 10
#: ``data.actor_ids`` keeps this many distinct actors.
MAX_ACTORS = 5
#: Width of ``group_key``.
GROUP_KEY_LENGTH = 80

#: Fields whose values are free text (the issue subject, the description):
#: a change of them is recorded without its values, so no row stores text.
TEXT_FIELDS: frozenset[str] = frozenset({"subject", "description"})


#: What a ``system`` row may be about (``data["subject"]["type"]``), besides nothing.
SYSTEM_SUBJECT_TYPES: frozenset[str] = frozenset(
    {"recurring_pattern", "mail_source", "inbound_failed", "inbound_probe"}
)


def group_key(
    kind: str,
    issue_id: int | None,
    meeting_id: int | None = None,
    *,
    conversation_id: int | None = None,
    subject: tuple[str, int] | None = None,
) -> str:
    """``<kind>:issue:<issue_id>`` (``meeting``, ``conversation`` likewise), the key unread rows merge on.

    ``system`` rows have neither: ``system:none``, or ``system:<type>:<id>``
    for one about a *subject* (a recurring pattern), so rows about two
    subjects never merge.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown notification kind {kind!r}")
    if (conversation_id is None) == (kind == NotificationKind.CONVERSATION):
        raise ValueError("a conversation notification names its conversation, and no other does")
    if conversation_id is not None:
        if issue_id is not None or meeting_id is not None or subject is not None:
            raise ValueError("a notification has one subject")
        return f"{kind}:conversation:{int(conversation_id)}"
    if subject is not None:
        return _subject_group_key(kind, issue_id, meeting_id, subject)
    if meeting_id is not None:
        if kind != NotificationKind.MEETING or issue_id is not None:
            raise ValueError("only meeting notifications name a meeting, and never an issue")
        return f"{kind}:meeting:{int(meeting_id)}"
    if kind == NotificationKind.MEETING:
        raise ValueError("a meeting notification names its meeting")
    if issue_id is None:
        if kind != NotificationKind.SYSTEM:
            raise ValueError("only system notifications go without an issue")
        return f"{kind}:none"
    return f"{kind}:issue:{int(issue_id)}"


def _subject_group_key(kind: str, issue_id: int | None, meeting_id: int | None, subject: tuple[str, int]) -> str:
    """``system:<type>:<id>`` of a ``system`` row about *subject* (:func:`group_key`)."""
    if kind != NotificationKind.SYSTEM or issue_id is not None or meeting_id is not None:
        raise ValueError("only system notifications name a subject, and never an issue or a meeting")
    if subject[0] not in SYSTEM_SUBJECT_TYPES:
        raise ValueError(f"unknown notification subject {subject[0]!r}")
    return f"{kind}:{subject[0]}:{int(subject[1])}"


def change_entry(field: str, old: Any, new: Any) -> dict[str, Any]:
    """One ``changes`` entry, ``{field, old, new}`` with raw values; text fields keep none."""
    if field in TEXT_FIELDS:
        return {"field": field, "old": None, "new": None}
    return {
        "field": field,
        "old": None if old is None else str(old),
        "new": None if new is None else str(new),
    }


def event_entry(
    *,
    journal_id: int | None,
    actor_id: int | None,
    at: datetime,
    changes: list[dict[str, Any]] | None = None,
    cascade_issues: int | None = None,
) -> dict[str, Any]:
    """One ``data.events`` entry; ``cascade_issues`` when it stands for that many updates of one batch."""
    entry = {"journal_id": journal_id, "actor_id": actor_id, "at": at.isoformat(), "changes": list(changes or [])}
    if cascade_issues is not None:
        entry["cascade_issues"] = cascade_issues
    return entry


def merge_data(older: Mapping[str, Any] | None, newer: Mapping[str, Any] | None) -> dict[str, Any]:
    """Fold two ``data`` documents into one: events in time order, the newest kept; actors newest first."""
    older = older or {}
    newer = newer or {}
    events = [*(older.get("events") or []), *(newer.get("events") or [])]
    events.sort(key=lambda e: str(e.get("at") or ""))
    actor_ids = [*(newer.get("actor_ids") or []), *(older.get("actor_ids") or [])]
    actors = list(dict.fromkeys(actor_id for actor_id in actor_ids if actor_id is not None))
    merged = {**older, **newer, "events": events[-MAX_EVENTS:], "actor_ids": actors[:MAX_ACTORS]}
    for key in REQUEST_KEYS:
        if key in merged:
            merged[key] = sorted({*(older.get(key) or []), *(newer.get(key) or [])})
    return merged


class NotificationPreference(Base, TimestampMixin):
    """One user's channels for one notification category, globally or for one project.

    One row per ``(user_id, project_id, category)``; ``project_id`` is null for
    the user's global choice. Lookup order: the project row, the global row,
    the built-in default.
    """

    __tablename__ = "notification_preferences"

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "project_id",
            "category",
            name="uq_notification_preferences_user_project_category",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(
            "category IN ('direct', 'comments', 'changes', 'system')",
            name="ck_notification_preferences_category",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    category: Mapped[str] = mapped_column(String(20), nullable=False)
    in_app: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")


class Notification(Base, TimestampMixin):
    """One item in a user's inbox: structure only, rendered when it is read.

    States: unread (``read_at`` and ``done_at`` null), read (``read_at`` set),
    done (``done_at`` set; marking done also sets ``read_at``).
    """

    __tablename__ = "notifications"

    __table_args__ = (
        Index("ix_notifications_inbox", "user_id", text("last_event_at DESC"), text("id DESC")),
        Index(
            "uq_notifications_unread_group",
            "user_id",
            "group_key",
            unique=True,
            postgresql_where=text("read_at IS NULL AND done_at IS NULL"),
        ),
        Index("ix_notifications_email_due_at", "email_due_at", postgresql_where=text("email_due_at IS NOT NULL")),
        # Retention: one range scan per kind of row (``notification_store.purge_statement``).
        Index(
            "ix_notifications_purge_settled",
            "last_event_at",
            postgresql_where=text("read_at IS NOT NULL OR done_at IS NOT NULL"),
        ),
        Index(
            "ix_notifications_purge_unread",
            "last_event_at",
            postgresql_where=text("read_at IS NULL AND done_at IS NULL"),
        ),
        CheckConstraint("project_id IS NOT NULL OR kind = 'system'", name="ck_notifications_project"),
        CheckConstraint("event_count >= 1", name="ck_notifications_event_count"),
        CheckConstraint(
            "num_nonnulls(issue_id, meeting_id, conversation_id) <= 1", name="ck_notifications_one_subject"
        ),
        Index("ix_notifications_meeting_id", "meeting_id", postgresql_where=text("meeting_id IS NOT NULL")),
        Index(
            "ix_notifications_conversation_id", "conversation_id", postgresql_where=text("conversation_id IS NOT NULL")
        ),
        # Which chats a reader's rows are about: asked by every page and change of the inbox.
        Index(
            "ix_notifications_user_conversation",
            "user_id",
            "conversation_id",
            postgresql_where=text("conversation_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    reason: Mapped[str] = mapped_column(String(30), nullable=False)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=True, index=True)
    # The meeting of a ``meeting`` row (never set together with ``issue_id``).
    meeting_id: Mapped[int | None] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=True)
    # The chat of a ``conversation`` row: no foreign key, conversations are in schema ``conv``. Its delete
    # takes the rows along (``chat_request_notifications.forget_chat``).
    conversation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # The latest history entry: the link anchor and the source of the excerpt.
    journal_id: Mapped[int | None] = mapped_column(
        ForeignKey("journals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The latest actor.
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    group_key: Mapped[str] = mapped_column(String(GROUP_KEY_LENGTH), nullable=False)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The sort key of the inbox.
    last_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # When an e-mail should go out; null when none is pending.
    email_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    emailed_event_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    @property
    def is_unread(self) -> bool:
        return self.read_at is None and self.done_at is None


class NotificationChannelConfig(Base, TimestampMixin):
    """Per-user configuration for a notification channel.

    Stores channel-specific credentials/identifiers:
    - telegram: {"chat_id": "123456789"}
    - discord: {"user_id": "987654321", "webhook_url": "..."}

    Email does not need a row here — it reads from User.email directly.
    """

    __tablename__ = "notification_channel_configs"

    __table_args__ = (UniqueConstraint("user_id", "channel_key", name="uq_user_channel"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # Led by uq_user_channel (user_id, channel_key).
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    channel_key: Mapped[str] = mapped_column(String(30), nullable=False)

    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    is_verified: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
