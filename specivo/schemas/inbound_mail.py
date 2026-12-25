"""Schemas of incoming mail: the HTTP source's answers and the mail sources admin API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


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
    """A change: rename, or switch on or off."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None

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
    last_polled_at: datetime | None
    last_success_at: datetime | None
    last_error: str | None
    consecutive_failures: int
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
