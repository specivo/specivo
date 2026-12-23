"""The instance's connection to a Specivo Speech service: where it is, its key, and how results come back.

One row per instance at most (``id`` is always 1), written only by a global
administrator (``specivo.services.speech.connection``). It is not a row of the
plain ``settings`` table because it holds two secrets, both sealed with
``secret_box`` under purposes of their own and never returned by any API:

- ``api_key_encrypted``: the key Specivo calls the service with
  (purpose :data:`SPEECH_API_KEY_PURPOSE`);
- ``webhook_secret_encrypted``: the signing secret of the webhook endpoint
  Specivo registered at the service (purpose :data:`SPEECH_WEBHOOK_SECRET_PURPOSE`).

``receiver_mode`` says how job results come back: ``webhook`` (the service
posts signed events to ``/api/v1/integrations/speech/webhook/``) or ``poll``
(no endpoint is registered; Specivo polls open jobs). Polling runs as a
fallback in both modes. ``enabled`` is the master switch: off, no new job
starts; open jobs finish or time out.

``capabilities`` is the last ``GET /v1/capabilities`` answer that succeeded,
with its time; ``last_check_error`` the service's error of the last check that
failed (``status``, ``code``, ``message``), cleared by the next good one.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin

#: ``secret_box`` purpose of the stored API key.
SPEECH_API_KEY_PURPOSE = "speech-api-key"
#: ``secret_box`` purpose of the stored webhook signing secret.
SPEECH_WEBHOOK_SECRET_PURPOSE = "speech-webhook-secret"  # noqa: S105 - a key derivation label, not a secret

#: The only id the row may have.
SPEECH_CONNECTION_ID = 1

RECEIVER_MODES = ("webhook", "poll")
BASE_URL_MAX = 500
ENDPOINT_ID_MAX = 100


class SpeechConnection(Base, TimestampMixin):
    """The one Specivo Speech service this instance may send recordings to."""

    __tablename__ = "speech_connection"
    __table_args__ = (
        CheckConstraint(f"id = {SPEECH_CONNECTION_ID}", name="ck_speech_connection_single_row"),
        CheckConstraint("receiver_mode IN ('webhook', 'poll')", name="ck_speech_connection_receiver_mode"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    base_url: Mapped[str] = mapped_column(String(BASE_URL_MAX), nullable=False)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    receiver_mode: Mapped[str] = mapped_column(String(10), nullable=False, server_default="poll")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # The webhook endpoint Specivo registered at the service (its id there) and its signing secret.
    webhook_endpoint_id: Mapped[str | None] = mapped_column(String(ENDPOINT_ID_MAX), nullable=True)
    webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the receiver last accepted, and last refused, a request (at most one update a minute each).
    webhook_last_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    webhook_last_rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    capabilities: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    capabilities_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_check_error: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    updated_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )

    def __repr__(self) -> str:
        return f"<SpeechConnection mode={self.receiver_mode} enabled={self.enabled}>"
