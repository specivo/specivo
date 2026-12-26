"""Schemas of incoming mail: the HTTP source's answers and the mail sources admin API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator

from specivo.services.inbound_mail.sources.imap_client import ImapConfig


class InboundDeliveryOut(BaseModel):
    """The HTTP source's answer: ``accepted`` (202) or ``duplicate`` (200). It never depends on the mail."""

    status: Literal["accepted", "duplicate"]


def _strip(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("name must not be empty")
    return value


class MailSourceCreate(BaseModel):
    """A new source. Only ``http`` is created here; an IMAP mailbox has its own fields."""

    name: str = Field(min_length=1, max_length=100)
    kind: Literal["http"] = "http"

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        return _strip(value) or value


class MailSourceUpdate(BaseModel):
    """A change: rename, switch on or off, set the storage share or whether headers are trusted.

    ``storage_share_mb`` given as null sets an equal share of the quota; left
    out, the share stays as it is.
    """

    name: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None
    storage_share_mb: int | None = Field(default=None, ge=0)
    trust_auth_results: bool | None = None

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str | None) -> str | None:
        return _strip(value)


class MailSourceOut(BaseModel):
    """A source without its credentials: neither the token nor the secret is ever read back."""

    model_config = {"from_attributes": True}

    id: int
    name: str
    kind: str
    is_active: bool
    #: The mailbox settings of an IMAP source (no password); empty for an HTTP source.
    config: dict[str, Any]
    last_polled_at: datetime | None
    last_success_at: datetime | None
    last_error: str | None
    consecutive_failures: int
    #: The raw mail this source may keep, in MB; null is an equal share of ``MAIL_IN_STORAGE_QUOTA_MB``.
    storage_share_mb: int | None
    #: Whether ``Authentication-Results`` headers on its mail are read.
    trust_auth_results: bool
    created_at: datetime
    created_by_id: int | None


class MailSourceCreated(MailSourceOut):
    """An HTTP source just created, with what is shown only now: its token, secret and URL."""

    token: str
    secret: str
    url: str


class MailSourceSecretRotated(MailSourceOut):
    """An HTTP source after a secret rotation, with the new secret (shown once)."""

    secret: str


class ImapSourceCreate(BaseModel):
    """A new IMAP source: its name, mailbox settings and password (never read back)."""

    name: str = Field(min_length=1, max_length=100)
    config: ImapConfig
    password: SecretStr = Field(min_length=1, max_length=1024)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        return _strip(value) or value


class ImapSourceUpdate(BaseModel):
    """New mailbox settings (all of them), a new password, or both.

    New settings that send the password to another host, port, TLS mode or
    user name need the password too.
    """

    config: ImapConfig | None = None
    password: SecretStr | None = Field(default=None, min_length=1, max_length=1024)


class MailSourceConnectionCheck(BaseModel):
    """The answer of "test connection": logged in and selected the folder, or the error; nothing was fetched."""

    ok: bool
    error: str | None = None
    #: Machine code of the failure: ``not_imap``, ``blocked_address``, ``unresolvable``, ``login_failed``,
    #: ``tls``, ``timeout``, ``refused``, ``network``, ``imap_error``, ``config``.
    reason: str | None = None
    #: How many messages the folder holds.
    messages: int | None = None
