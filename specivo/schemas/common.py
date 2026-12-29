"""Common Pydantic schemas used across the API."""

from decimal import Decimal

from pydantic import BaseModel, Field

#: The largest number of hours an hour column stores (``Numeric(10, 2)``): estimates of issues and templates.
MAX_HOURS = Decimal("99999999.99")


class IdName(BaseModel):
    """Simple ID + name pair for lookup values (status, priority, tracker)."""

    id: int
    name: str


class EntityRef(BaseModel):
    """Universal entity reference for API responses."""

    type: str
    key: str
    id: int
    url: str
    title: str | None = None
    project_key: str | None = None
    parent_key: str | None = None


class PaginatedResponse[T](BaseModel):
    """Generic paginated list response.

    Usage::

        class IssueListResponse(PaginatedResponse[IssueOut]):
            pass

    Or directly as ``PaginatedResponse[IssueOut]`` in response_model.
    """

    total_count: int
    offset: int
    limit: int
    items: list[T]


# Error schemas — canonical definitions live here, used by exception handlers.


class ErrorDetail(BaseModel):
    code: str
    message: str
    field: str | None = None
    details: dict | None = None


class ErrorResponse(BaseModel):
    errors: list[ErrorDetail]


class HealthResponse(BaseModel):
    status: str
    database: str
    redis: str
    #: Valkey's memory against VALKEY_MEMORY_WARN_MB: ok, high or unknown (specivo.core.valkey_memory).
    redis_memory: str = "unknown"
    #: Conversation partitions: ok, missing (next month), blocked (a month pointed into from another, as the daily
    #: task last read it) or unknown (specivo.services.conversation_partitions). "unknown" is deliberately not
    #: degraded: a fresh install, or a worker not yet run since the upgrade, has no reading yet.
    partitions: str = "unknown"
    replica: str | None = Field(default=None, exclude_if=lambda value: value is None)
    version: str
