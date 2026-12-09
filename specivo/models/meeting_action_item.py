"""Action items of a meeting: what someone is to do, from a passage or written for the meeting as a whole.

``meeting_action_items``
    ``meeting_id`` (``ON DELETE CASCADE``: the items go with the meeting) and
    ``project_id`` (the meeting's), the ``text`` of the item, an assignee (a
    user or an external participant of the meeting, at most one), a due day,
    the passage it was taken from (``source_passage_id``: schema ``conv``, no
    foreign key; the passage hooks clear it when the passage goes,
    ``meeting_outcome_hooks``), the issue made from it (``issue_id``,
    ``ON DELETE SET NULL``: deleting the meeting keeps the issue, deleting the
    issue leaves the item without one) and its stored ``status``:

    - ``open``: still to do;
    - ``done``: marked done by hand (an item without an issue);
    - ``dropped``: no longer to do.

    An item with an issue **reads** as done while that issue is closed (its
    status is of the ``closed`` category) and as open again when the issue
    is reopened (``meeting_action_item_service.state_of``); the stored status
    is not changed by the issue.

    ``ProvenanceMixin`` records who made it, through which key, for whom.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, Integer, String
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin
from specivo.models.provenance import ProvenanceMixin, provenance_table_args

STATUS_OPEN = "open"
STATUS_DONE = "done"
STATUS_DROPPED = "dropped"
STATUSES: tuple[str, ...] = (STATUS_OPEN, STATUS_DONE, STATUS_DROPPED)

TEXT_MAX = 1000

STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")"
ONE_ASSIGNEE_CHECK_SQL = "num_nonnulls(assignee_user_id, assignee_external_id) <= 1"
TEXT_CHECK_SQL = "length(btrim(text)) > 0"

#: Nullable foreign keys and soft references of the table, each with a partial index (most rows hold none).
OPTIONAL_COLUMNS: tuple[str, ...] = ("assignee_user_id", "assignee_external_id", "issue_id", "source_passage_id")


class MeetingActionItem(Base, TimestampMixin, ProvenanceMixin):
    """One action item of a meeting; see the module docstring."""

    __tablename__ = "meeting_action_items"

    __table_args__ = (
        CheckConstraint(STATUS_CHECK_SQL, name="ck_meeting_action_items_status"),
        CheckConstraint(ONE_ASSIGNEE_CHECK_SQL, name="ck_meeting_action_items_one_assignee"),
        CheckConstraint(TEXT_CHECK_SQL, name="ck_meeting_action_items_text"),
        # A meeting's items in order; also the index of the meeting's foreign key.
        Index("ix_meeting_action_items_meeting_id", "meeting_id", "id"),
        # The open items of a project (the project list, the knowledge health rule).
        Index("ix_meeting_action_items_project_id_status", "project_id", "status"),
        *(
            Index(f"ix_meeting_action_items_{column}", column, postgresql_where=sql_text(f"{column} IS NOT NULL"))
            for column in OPTIONAL_COLUMNS
        ),
        *provenance_table_args("meeting_action_items"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    # The column is "text" (as the design names it); ``sql_text`` above is SQLAlchemy's ``text``.
    text: Mapped[str] = mapped_column(String(TEXT_MAX), nullable=False)
    assignee_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assignee_external_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_participants.id", ondelete="SET NULL"), nullable=True
    )
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    source_passage_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(
        String(8), nullable=False, default=STATUS_OPEN, server_default=sql_text(f"'{STATUS_OPEN}'")
    )

    def __repr__(self) -> str:
        return f"<MeetingActionItem id={self.id} meeting_id={self.meeting_id} status={self.status!r}>"
