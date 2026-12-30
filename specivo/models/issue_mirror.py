"""Mirrored forge issues: which Specivo issue mirrors which issue of a connected repository.

One row per (project, provider, host, forge issue id). The row is claimed
(inserted) before the Specivo issue is created, in the same transaction, so a
second delivery for the same forge issue waits on the unique key and then
finds the finished link instead of creating a second issue.

The row outlives the issue and the integration on purpose:

- deleting the Specivo issue sets ``issue_id`` to null, and the trigger
  ``trg_mirrored_issues_issue_deleted`` (migrations 0232 and 0240) clears the
  reporter, the URL and ``applied`` and sets ``link_state = 'issue_deleted'``, so a redelivery does
  not bring the issue back;
- an issue transferred to another repository gets a new forge id. The row
  moves on to it, and a row without an issue stays behind under the old id
  (``link_state = 'transferred'``, ``applied.moved_to`` the id of the moved
  row), so a late event of the old repository finds the moved row;
- an issue that was gone before it was mirrored leaves a marker, a row
  without an issue and with ``applied.marks``, so a late event does not create
  it. A mark counts only for the integration that set it;
- disconnecting the repository sets ``integration_id`` to null, so
  reconnecting it finds the old links.

``project_id`` is the integration's project and never changes, even when the
Specivo issue is moved later, so a move creates no second copy.

``mirrored_comments`` has one row per comment of a mirrored issue. It hangs on
the link and names the forge issue it was supplied under. After a transfer the
row left behind under the old issue id says who may still speak for that id, so
an old repository finds the copies it supplied and no others.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin

LINK_LINKED = "linked"
LINK_ISSUE_DELETED = "issue_deleted"
#: The forge issue went to a repository that is not connected to the project.
LINK_TRANSFERRED = "transferred"
LINK_DELETED_ON_FORGE = "deleted_on_forge"
LINK_STATES = (LINK_LINKED, LINK_ISSUE_DELETED, LINK_TRANSFERRED, LINK_DELETED_ON_FORGE)


class MirroredIssue(Base, TimestampMixin):
    """A forge issue and the Specivo issue that mirrors it.

    ``external_id`` is the forge's issue id as text (not the number people
    see). ``external_url`` is built from the host, the repository and the
    number, never taken from the payload. ``reporter_login`` is a login that
    matched GitHub's login pattern, else ``unknown``. ``applied`` keeps
    fingerprints of the values last taken from the forge, never the text
    (``specivo.services.issue_mirror.applied``).
    """

    __tablename__ = "mirrored_issues"
    __table_args__ = (
        Index("uq_mirrored_issues_project_external", "project_id", "provider", "host", "external_id", unique=True),
        Index("uq_mirrored_issues_issue_id", "issue_id", unique=True, postgresql_where=text("issue_id IS NOT NULL")),
        Index("ix_mirrored_issues_integration_id", "integration_id"),
        # Search finds a linked issue by its forge number ("#8", "GitHub #8").
        Index("ix_mirrored_issues_external_number", "external_number", postgresql_where=text("issue_id IS NOT NULL")),
        # The marks of a repository, taken back when it is replaced (issue_mirror.settings.restart).
        Index("ix_mirrored_issues_without_issue", "project_id", postgresql_where=text("issue_id IS NULL")),
        CheckConstraint(
            "link_state IN ('linked', 'issue_deleted', 'transferred', 'deleted_on_forge')",
            name="ck_mirrored_issues_link_state",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # The unique key leads with project_id, so it also serves as the foreign key's index.
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("repository_integrations.id", ondelete="SET NULL"), nullable=True
    )
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"), nullable=True)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    external_repo_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    external_number: Mapped[int] = mapped_column(Integer, nullable=False)
    repo_full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    external_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    reporter_login: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reporter_association: Mapped[str | None] = mapped_column(String(40), nullable=True)
    external_state: Mapped[str | None] = mapped_column(String(20), nullable=True)
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    applied: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    link_state: Mapped[str] = mapped_column(String(20), nullable=False, default=LINK_LINKED, server_default=LINK_LINKED)

    def __repr__(self) -> str:
        return f"<MirroredIssue id={self.id} {self.repo_full_name}#{self.external_number} issue={self.issue_id}>"


class MirroredComment(Base, TimestampMixin):
    """A comment on a mirrored forge issue and the Specivo comment that copies it.

    ``supplied_under`` is the forge id of the issue (``MirroredIssue.external_id``)
    the last event about the comment named, and ``external_id`` the comment's
    id there. Each repository an issue was in has comment ids of its own.
    ``journal_id`` is null once the comment was deleted on the forge (also
    when it was never copied): the row stays, so a late event does not bring
    the text back. The row goes with the Specivo comment. ``taken`` is the
    fingerprint (``issue_mirror.applied``) of the forge's text the comment
    has, or would have if nobody had changed it here; never the text.
    """

    __tablename__ = "mirrored_comments"
    __table_args__ = (
        Index("uq_mirrored_comments_link_external", "mirrored_issue_id", "supplied_under", "external_id", unique=True),
        Index(
            "uq_mirrored_comments_journal_id",
            "journal_id",
            unique=True,
            postgresql_where=text("journal_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # The unique key leads with it, so it also serves as the foreign key's index.
    mirrored_issue_id: Mapped[int] = mapped_column(ForeignKey("mirrored_issues.id", ondelete="CASCADE"), nullable=False)
    supplied_under: Mapped[str] = mapped_column(String(64), nullable=False)
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # When and by whom (the forge's user id) it was written there: recognizes it after a transfer that
    # changed its id. The author goes with the text.
    provider_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    author_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    journal_id: Mapped[int | None] = mapped_column(ForeignKey("journals.id", ondelete="CASCADE"), nullable=True)
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    taken: Mapped[str | None] = mapped_column(String(64), nullable=True)

    def __repr__(self) -> str:
        return f"<MirroredComment id={self.id} link={self.mirrored_issue_id} journal={self.journal_id}>"
