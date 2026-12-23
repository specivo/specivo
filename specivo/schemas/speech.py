"""Request and response models of the speech service connection's admin API.

The API key is write-only: :class:`SpeechConnectionPatch` takes it as a
``SecretStr`` (never in a repr or a log), and :class:`SpeechConnectionOut`
says only whether one is stored (``has_api_key``). The webhook signing secret
is never taken or shown at all.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

ReceiverMode = Literal["webhook", "poll"]


class SpeechConnectionPatch(BaseModel):
    """A change of the connection. A field left out keeps its value; ``api_key`` "" removes the key."""

    model_config = ConfigDict(extra="forbid")

    base_url: str | None = Field(
        default=None,
        max_length=500,
        description="The service's base URL (https, or http for a host on a private network), without /v1",
    )
    api_key: SecretStr | None = Field(
        default=None, max_length=1000, description="The service's API key (write-only); empty removes it"
    )
    receiver_mode: ReceiverMode | None = Field(
        default=None, description="webhook: the service posts results; poll: Specivo polls open jobs"
    )
    enabled: bool | None = Field(default=None, description="The master switch; off stops new jobs")


class SpeechServiceErrorOut(BaseModel):
    status: int | None = Field(description="The service's HTTP status; null when it could not be reached")
    code: str = Field(description="The service's error code, or unreachable / bad_response")
    message: str
    request_id: str | None = None


class SpeechCheckOut(BaseModel):
    ok: bool | None = Field(description="Whether the last check succeeded; null before the first")
    at: datetime | None
    error: SpeechServiceErrorOut | None


class SpeechWebhookOut(BaseModel):
    url: str = Field(description="The receiver's address the service posts to")
    registered: bool
    endpoint_id: str | None = Field(description="The endpoint's id at the service")
    has_secret: bool
    registered_at: datetime | None
    last_received_at: datetime | None
    last_rejected_at: datetime | None


class SpeechConnectionOut(BaseModel):
    configured: bool = Field(description="Whether a connection was saved")
    base_url: str | None
    has_api_key: bool
    receiver_mode: ReceiverMode
    default_receiver_mode: ReceiverMode = Field(description="webhook when APP_URL is a public address, else poll")
    enabled: bool
    webhook: SpeechWebhookOut
    capabilities: dict[str, Any] | None = Field(description="The last capabilities the service reported")
    capabilities_checked_at: datetime | None
    last_check: SpeechCheckOut
    updated_at: datetime | None
    updated_by_id: int | None
