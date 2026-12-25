"""Channel abstraction for the notification dispatch layer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class NotificationPayload:
    """Channel-agnostic notification content.

    Built by ``notification_email.build_payload`` once per recipient, in the recipient's
    language and timezone, and consumed by every channel. Each channel formats
    this into its own wire format.
    """

    event_type: str
    entity_type: str
    entity_id: int
    project_id: int
    project_key: str
    actor_name: str
    actor_id: int
    title: str
    body_plain: str
    body_html: str | None
    issue_key: str | None = None
    issue_subject: str | None = None
    comment_text: str | None = None
    entity_url: str | None = None
    # One translated line saying what happened ("Alice commented"); email puts
    # it first in the body, since the subject stays the same for an issue.
    event_text: str | None = None
    # The whole plain-text part of the mail, rendered next to body_html; when
    # missing, the email channel puts one together from the fields above.
    body_text: str | None = None
    reply_token: str | None = field(default=None, repr=False)
    reply_address_template: str = ""


@runtime_checkable
class NotificationChannel(Protocol):
    """Interface for a notification delivery channel."""

    @property
    def channel_key(self) -> str: ...

    def is_configured_for_user(self, user_channel_config: dict | None) -> bool: ...

    def dispatch(self, payload: NotificationPayload, user_channel_config: dict) -> None: ...
