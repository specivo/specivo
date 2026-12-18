"""Pydantic schemas for credential broker API."""

from datetime import datetime

from pydantic import BaseModel, Field

from specivo.core.constants import (
    CREDENTIAL_TTL_DEFAULT_MINUTES,
    CREDENTIAL_TTL_MAX_MINUTES,
    CREDENTIAL_TTL_MIN_MINUTES,
)

# ---------------------------------------------------------------------------
# External Systems
# ---------------------------------------------------------------------------


class ExternalSystemCreate(BaseModel):
    system_type: str
    name: str
    config: dict


class ExternalSystemOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    system_type: str
    name: str
    config: dict = Field(description="The configuration with every secret value masked as '********'.")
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
    agent_user_id: int
    action: str
    details: dict
    created_at: datetime
