"""Pydantic schemas of the agent activity ingest contract v1 (``docs/contracts/agent-activity/v1/``)."""

from __future__ import annotations

from pydantic import AwareDatetime, BaseModel, Field

from specivo.schemas.ai_usage import AiUsageIngestProblemOut, AiUsageIngestRateLimitOut, AiUsageIngestSummaryOut


class AgentActivityIngestInfoOut(BaseModel):
    """What the activity ingest endpoint accepts (``info.schema.json``)."""

    versions: list[str] = Field(description="Contract versions accepted in the batch's 'schema', newest first")
    max_records: int
    max_bytes: int
    max_age_days: int
    rate_limit: AiUsageIngestRateLimitOut | None
    server_time: AwareDatetime
    levels: list[str] = Field(description="Record levels the server accepts, least revealing first")
    categories: list[str] = Field(description="Category keys of categories and timeline")
    limits: dict[str, int] = Field(description="Most items per array property of a record")
    optional_fields: list[str] = Field(
        description="Record properties added within v1 that the server accepts; send them only when listed"
    )


class AgentActivityIngestRecordOut(BaseModel):
    index: int
    idempotency_key: str | None
    status: str = Field(description="created, updated, unchanged or rejected")
    activity_id: int | None
    revision: int | None
    usage_entry_id: int | None = Field(description="The usage entry the activity is anchored to")
    warnings: list[AiUsageIngestProblemOut]
    error: AiUsageIngestProblemOut | None


class AgentActivityIngestOut(BaseModel):
    """The response to a batch (``result.schema.json``): one result per record, in order."""

    schema_: str = Field(alias="schema", serialization_alias="schema")
    server_time: AwareDatetime
    summary: AiUsageIngestSummaryOut
    results: list[AgentActivityIngestRecordOut]
    warnings: list[AiUsageIngestProblemOut]

    model_config = {"populate_by_name": True}
