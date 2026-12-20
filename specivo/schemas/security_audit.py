"""Pydantic schemas for security audit logs."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from specivo.core.constants import AUDIT_LOG_COUNT_CAP, AUDIT_LOG_DEFAULT_DAYS
from specivo.schemas.common import PaginatedResponse


class AuditLogOut(BaseModel):
    """Single audit log entry for API responses.

    ``user_login`` and ``project_key`` name the user and project the row
    refers to; they are ``None`` when the row names none, or when the user or
    project has been deleted since (the ids are not foreign keys).
    """

    id: int
    event_id: uuid.UUID | None = Field(
        default=None, description="The event's stable id (UUIDv7), as in the export feed"
    )
    schema_version: int = Field(default=1, description="The version of this event type's details shape")
    event_type: str
    user_id: int | None = None
    user_login: str | None = None
    resource_type: str | None = None
    resource_id: int | None = None
    project_id: int | None = None
    project_key: str | None = None
    permission: str | None = None
    agent_session_id: int | None = None
    ip_address: str | None = None
    request_id: str | None = None
    user_agent: str | None = None
    details: dict = {}
    created_at: datetime

    model_config = {"from_attributes": True}


class AuditLogListResponse(PaginatedResponse[AuditLogOut]):
    """Paginated audit log response, with the time range it read."""

    total_is_lower_bound: bool = Field(
        default=False,
        description=(
            f"True when counting stopped: more rows match than total_count says. The count stops one row "
            f"past {AUDIT_LOG_COUNT_CAP} matches (total_count {AUDIT_LOG_COUNT_CAP + 1}, shown as "
            f"{AUDIT_LOG_COUNT_CAP}+), or one row past the end of the requested page when that lies further, "
            "so `while offset < total_count` keeps paging. Page with has_more to be sure."
        ),
    )
    has_more: bool = Field(default=False, description="True when rows follow this page.")
    after: datetime | None = Field(
        default=None,
        description=(
            f"Start of the range read (inclusive); null when there is none. Without an after parameter it is "
            f"{AUDIT_LOG_DEFAULT_DAYS} days before the end of the range (before, or now), unless user_id, login "
            "or ip_address was given or all_time was true."
        ),
    )
    before: datetime | None = Field(default=None, description="End of the range read (exclusive); none: up to now.")
