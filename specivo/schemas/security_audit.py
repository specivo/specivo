"""Pydantic schemas for security audit logs."""

from __future__ import annotations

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
            f"True when counting stopped: more rows match than total_count says. The count stops at "
            f"{AUDIT_LOG_COUNT_CAP} matches (shown as {AUDIT_LOG_COUNT_CAP}+), or at the end of the "
            "requested page when that lies further."
        ),
    )
    after: datetime | None = Field(
        default=None,
        description=(
            f"Start of the range read (inclusive). Without an after parameter it is {AUDIT_LOG_DEFAULT_DAYS} days "
            "before the end of the range (before, or now)."
        ),
    )
    before: datetime | None = Field(default=None, description="End of the range read (exclusive); none: up to now.")
