"""Schemas of the incoming mail administration API: the ``mail_in.*`` settings and the message log."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, StrictInt, field_validator

from specivo.services.inbound_mail.settings import AUTHSERV_IDS_MAX


class MailInSettingsIn(BaseModel):
    """Every incoming mail setting, as an administrator saves them.

    The body replaces the settings as a whole, so every setting is required: a
    field left out is refused rather than reset to a default.
    """

    enabled: StrictBool
    reply_enabled: StrictBool
    reply_address_template: str = Field(max_length=320)
    reply_project_default: Literal["on", "off"]
    #: Days a reply address stays valid; 0 never expires.
    reply_token_ttl_days: StrictInt
    from_match: Literal["required", "warn", "off"]
    auth_results: Literal["when_present", "required", "off"]
    #: The ``authserv-id``s of the operator's own receiving servers.
    authserv_ids: list[str] = Field(max_length=AUTHSERV_IDS_MAX)
    rejection_notices: Literal["on", "off"]
    reply_key_generation: StrictInt
    #: Until when reply addresses of the previous key generation still work (with a time zone); null for none.
    reply_key_previous_until: datetime | None
    #: Confirms a key generation that moves by more than one (older addresses then get no grace period).
    confirm_generation_jump: StrictBool = False
    confirm_previous_key_grace: StrictBool = Field(
        default=False,
        description="Apply the submitted grace deadline. Without confirmation, a generation change clears the deadline "
        "and a save with the same generation keeps the current deadline unless the submitted value is null.",
    )

    @field_validator("authserv_ids")
    @classmethod
    def strip_ids(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]


class MailInSettingsOut(BaseModel):
    """The settings in force, with what the settings page shows next to them."""

    enabled: bool
    reply_enabled: bool
    reply_address_template: str
    reply_project_default: str
    reply_token_ttl_days: int
    from_match: str
    auth_results: str
    authserv_ids: list[str]
    rejection_notices: str
    reply_key_generation: int
    reply_key_previous_until: datetime | None
    #: The reply address the template renders for an example token, and its length.
    example_address: str | None
    example_length: int | None
    warnings: list[str]
    #: ``MAIL_IN_LOG_RETENTION_DAYS``: the longest reply address lifetime accepted.
    log_retention_days: int


class InboundMessageOut(BaseModel):
    """One line of the message log. Header values are the sender's text: show them as text only."""

    id: int
    received_at: datetime
    source_id: int | None
    source_name: str | None
    from_address: str | None
    from_name: str | None
    subject: str | None
    classification: str | None
    status: str
    reason: str | None
    handler: str | None
    sender_user_id: int | None
    sender_name: str | None
    issue_id: int | None
    issue_key: str | None
    journal_id: int | None
    raw_size: int
    #: Whether the raw message is still kept (it can be downloaded).
    raw_kept: bool
    #: Whether "Process again" applies.
    can_reprocess: bool


class InboundMessageDetailOut(InboundMessageOut):
    """A message with everything the log knows about it."""

    message_id: str | None
    envelope_from: str | None
    envelope_to: list[str]
    auth_results: dict[str, Any] | None
    trust_level: str | None
    project_id: int | None
    attempts: int
    next_attempt_at: datetime | None
    processed_at: datetime | None
    error: str | None
    #: Notes for the log: skipped attachments (reasons only), the notice requested, what classified it.
    details: dict[str, Any]


class InboundMessagePageOut(BaseModel):
    """One page of the log, newest first; ``next_cursor`` is None on the last page."""

    items: list[InboundMessageOut]
    next_cursor: str | None


class MailSourcePurgedOut(BaseModel):
    """What purging a source's stored raw mail removed."""

    files: int
