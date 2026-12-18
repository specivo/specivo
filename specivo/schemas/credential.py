"""Pydantic schemas for credential broker API."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from specivo.core.constants import (
    CREDENTIAL_TTL_DEFAULT_MINUTES,
    CREDENTIAL_TTL_MAX_MINUTES,
    CREDENTIAL_TTL_MIN_MINUTES,
)

# ---------------------------------------------------------------------------
# External Systems
# ---------------------------------------------------------------------------


class ExternalSystemIn(BaseModel):
    """A system to register: its settings, and its secrets apart.

    ``config`` must hold no secret (422 ``secret_in_config`` names the path).
    ``secrets`` maps names to strings; it is sealed and never returned. Its
    values are typed loosely on purpose and checked by the service, so a
    refused value is never echoed in the error.
    """

    system_type: str = Field(min_length=1, max_length=30)
    name: str = Field(min_length=1, max_length=255)
    config: dict[str, Any] = Field(default_factory=dict, description="Settings that are not secret.")
    secrets: dict[str, Any] = Field(
        default_factory=dict,
        description="Write-only: name to string. Sealed at rest; responses list only the names.",
        json_schema_extra={"additionalProperties": {"type": "string"}},
    )


class ExternalSystemOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    system_type: str
    name: str
    config: dict = Field(description="Settings that are not secret.")
    secret_names: list[str] = Field(description="The names of the stored secrets; their values are never returned.")
    is_active: bool
    created_at: datetime
    updated_at: datetime


class ExternalSystemReactivationPreview(BaseModel):
    restorable_credentials: int


class ExternalSystemReactivated(ExternalSystemOut):
    restored_credentials: int


# ---------------------------------------------------------------------------
# Issued Credentials
# ---------------------------------------------------------------------------


class CredentialIssueRequest(BaseModel):
    system_id: int
    agent_user_id: int
    scope: dict
    ttl_minutes: int = Field(
        CREDENTIAL_TTL_DEFAULT_MINUTES, ge=CREDENTIAL_TTL_MIN_MINUTES, le=CREDENTIAL_TTL_MAX_MINUTES
    )


class IssuedCredentialOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    system_id: int
    agent_user_id: int
    scope: dict
    expires_at: datetime
    revoked_at: datetime | None
    created_at: datetime
    updated_at: datetime


class CredentialIssueResponse(BaseModel):
    credential: IssuedCredentialOut
    raw_token: str


# ---------------------------------------------------------------------------
# Audit Log
# ---------------------------------------------------------------------------


class CredentialAuditLogOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    credential_id: int | None
    system_id: int | None = Field(description="Null once the external system has been deleted.")
    system_name: str
    agent_user_id: int | None = Field(description="Null once the agent account has been deleted.")
    agent_login: str
    action: str
    details: dict
    created_at: datetime
