"""Jobs of a meeting at the speech service: transcribe or convert its recording, and what came back.

One row per job Specivo asked the service for (``specivo.services.speech.meeting_jobs``):

- ``kind``: ``transcribe`` (a transcript, imported as passages), ``convert`` (a
  playback copy of the recording) or ``redact`` (reserved for the audio
  redaction; nothing submits it yet).
- ``status``: ``queued`` until the service runs it, ``running``, then
  ``succeeded``, ``failed`` or ``cancelled``. At most one ``queued`` or
  ``running`` job per meeting and kind (a partial unique index).
- What was sent: the meeting's recording at the time (``attachment_id``, its
  size and duration), with a generic file name and the random ``client_ref``
  only: no title, names or project key. ``options`` are the project's speech
  settings as they were sent (language, diarisation, processing, playback copy).
- The service's ids: its file (``service_file_id``), job and transcript or
  output file. ``delivery`` says how the result is expected to come back
  (``webhook`` or ``poll``) and ``delivery_note`` why polling when a webhook
  was configured but is not registered (``webhook_unavailable``).
- What came back: ``error_code`` and ``error_message`` of a failure, the
  service's ``warnings`` and the ``models`` its stages named (from the
  transcript), and ``result``: ``imported`` (passages stored), ``pending``
  (the transcript waits in ``pending_content`` until someone imports it, or
  ``pending_expires_at`` passes), ``expired``, ``stored`` (a playback copy is
  the meeting's media), ``discarded`` (a copy for a recording that changed
  meanwhile) or ``null``.
- Clean-up at the service: after the result was fetched (or the job failed),
  Specivo deletes the job and the uploaded source there; the deletion
  receipt ids are kept in ``deletion_receipts`` (``cleanup_status``
  ``pending``, ``done`` or ``failed``; a task retries).

Who asked is the provenance (``ProvenanceMixin``): ``created_by_id`` the
requester (a person, or an agent's account), ``created_on_behalf_of_id`` the
person an agent worked for, with the key and agent session. A job lives in
the core schema next to ``meetings``: it points at core rows (the meeting,
its attachment, users), never at a ``conv`` row.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin
from specivo.models.provenance import ProvenanceMixin, provenance_table_args

KIND_TRANSCRIBE = "transcribe"
KIND_CONVERT = "convert"
KIND_REDACT = "redact"
KINDS: tuple[str, ...] = (KIND_TRANSCRIBE, KIND_CONVERT, KIND_REDACT)

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUSES: tuple[str, ...] = (STATUS_QUEUED, STATUS_RUNNING, STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED)
OPEN_STATUSES: tuple[str, ...] = (STATUS_QUEUED, STATUS_RUNNING)

RESULT_IMPORTED = "imported"
RESULT_PENDING = "pending"
RESULT_EXPIRED = "expired"
RESULT_STORED = "stored"
RESULT_DISCARDED = "discarded"
RESULTS: tuple[str, ...] = (RESULT_IMPORTED, RESULT_PENDING, RESULT_EXPIRED, RESULT_STORED, RESULT_DISCARDED)

CLEANUP_PENDING = "pending"
CLEANUP_DONE = "done"
CLEANUP_FAILED = "failed"
CLEANUP_STATUSES: tuple[str, ...] = (CLEANUP_PENDING, CLEANUP_DONE, CLEANUP_FAILED)

DELIVERY_WEBHOOK = "webhook"
DELIVERY_POLL = "poll"
DELIVERIES: tuple[str, ...] = (DELIVERY_WEBHOOK, DELIVERY_POLL)

CLIENT_REF_MAX = 64
SERVICE_ID_MAX = 100
ERROR_CODE_MAX = 64
ERROR_MESSAGE_MAX = 300


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


#: Check constraint SQL, shared by the model and the migration.
KIND_CHECK_SQL = _in("kind", KINDS)
STATUS_CHECK_SQL = _in("status", STATUSES)
RESULT_CHECK_SQL = "result IS NULL OR " + _in("result", RESULTS)
CLEANUP_CHECK_SQL = "cleanup_status IS NULL OR " + _in("cleanup_status", CLEANUP_STATUSES)
DELIVERY_CHECK_SQL = _in("delivery", DELIVERIES)
#: A pending import has its transcript and its expiry; nothing else keeps a transcript.
PENDING_CHECK_SQL = (
    "(result IS NOT DISTINCT FROM 'pending') = (pending_content IS NOT NULL AND pending_expires_at IS NOT NULL)"
)
#: The SQL of the open-job predicate (the partial unique index and the poll's index).
OPEN_SQL = "status IN ('queued', 'running')"


class SpeechJob(Base, TimestampMixin, ProvenanceMixin):
    """One job of a meeting at the speech service; see the module docstring."""

    __tablename__ = "speech_jobs"
    __table_args__ = (
        CheckConstraint(KIND_CHECK_SQL, name="ck_speech_jobs_kind"),
        CheckConstraint(STATUS_CHECK_SQL, name="ck_speech_jobs_status"),
        CheckConstraint(RESULT_CHECK_SQL, name="ck_speech_jobs_result"),
        CheckConstraint(CLEANUP_CHECK_SQL, name="ck_speech_jobs_cleanup_status"),
        CheckConstraint(DELIVERY_CHECK_SQL, name="ck_speech_jobs_delivery"),
        CheckConstraint(PENDING_CHECK_SQL, name="ck_speech_jobs_pending"),
        Index("uq_speech_jobs_client_ref", "client_ref", unique=True),
        Index(
            "uq_speech_jobs_service_job_id",
            "service_job_id",
            unique=True,
            postgresql_where=text("service_job_id IS NOT NULL"),
        ),
        Index("uq_speech_jobs_open_per_kind", "meeting_id", "kind", unique=True, postgresql_where=text(OPEN_SQL)),
        Index("ix_speech_jobs_meeting_id", "meeting_id", "id"),
        Index("ix_speech_jobs_project_id", "project_id", "id"),
        Index("ix_speech_jobs_open", "submitted_at", postgresql_where=text(OPEN_SQL)),
        Index(
            "ix_speech_jobs_pending_expires_at",
            "pending_expires_at",
            postgresql_where=text("pending_expires_at IS NOT NULL"),
        ),
        Index(
            "ix_speech_jobs_cleanup", "finished_at", postgresql_where=text("cleanup_status IN ('pending', 'failed')")
        ),
        Index("ix_speech_jobs_attachment_id", "attachment_id", postgresql_where=text("attachment_id IS NOT NULL")),
        *provenance_table_args("speech_jobs"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # SET NULL, not CASCADE: a job outlives its meeting and project until the service holds nothing of it
    # (the sweep fails it, drops a waiting transcript and cleans up; ``job_sweep``).
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    meeting_id: Mapped[int | None] = mapped_column(ForeignKey("meetings.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default=STATUS_QUEUED, server_default=text(f"'{STATUS_QUEUED}'")
    )
    client_ref: Mapped[str] = mapped_column(String(CLIENT_REF_MAX), nullable=False)
    attachment_id: Mapped[int | None] = mapped_column(ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True)
    media_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    media_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    options: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    delivery: Mapped[str] = mapped_column(
        String(8), nullable=False, default=DELIVERY_POLL, server_default=text(f"'{DELIVERY_POLL}'")
    )
    delivery_note: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # How the job was asked for, fixed at the submit: through an API key (the key may be deleted later,
    # which clears created_via_api_key_id but never this), started by an upload, and whether the person
    # confirmed sending a restricted meeting.
    submitted_via_key: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    automatic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    confirmed_restricted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    service_file_id: Mapped[str | None] = mapped_column(String(SERVICE_ID_MAX), nullable=True)
    service_job_id: Mapped[str | None] = mapped_column(String(SERVICE_ID_MAX), nullable=True)
    transcript_id: Mapped[str | None] = mapped_column(String(SERVICE_ID_MAX), nullable=True)
    output_file_id: Mapped[str | None] = mapped_column(String(SERVICE_ID_MAX), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(ERROR_CODE_MAX), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(ERROR_MESSAGE_MAX), nullable=True)
    warnings: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    models: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    result: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # The service's transcript (canonical JSON, at most TRANSCRIPT_MAX_BYTES) while it waits for an import.
    pending_content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    pending_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleanup_status: Mapped[str | None] = mapped_column(String(8), nullable=True)
    cleanup_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    deletion_receipts: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The send's claim on a queued job: no other send starts before this time (one chain of sends per job).
    next_send_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def requested_by_id(self) -> int | None:
        """Who asked: a person, or an agent's account (the provenance's creator)."""
        return self.created_by_id

    @property
    def on_behalf_of_id(self) -> int | None:
        """The person an agent asked for (the provenance's person acted for)."""
        return self.created_on_behalf_of_id

    def __repr__(self) -> str:
        return f"<SpeechJob id={self.id} meeting_id={self.meeting_id} kind={self.kind} status={self.status}>"
