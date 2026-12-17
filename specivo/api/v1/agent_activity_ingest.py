"""Agent activity ingest API, contract v1 (``docs/contracts/agent-activity/v1/README.md``).

- ``GET /agent-activity/ingest``: the versions, limits, server time, levels,
  categories and optional record fields the server accepts. A reporter sends
  activity only to a server that answers it.
- ``POST /agent-activity/ingest``: a batch of activity records, upserted one by one.

Envelope handling, status codes, authentication and the rate limit are those
of the AI usage ingest (:mod:`specivo.api.v1.ingest_common`): 200 with one
result per record whenever the envelope is readable; 400 ``invalid_json``,
``invalid_batch``, ``unsupported_schema``; 413 ``batch_too_large`` over 1 MiB
or 500 records; 429 with ``Retry-After``. The limit counts batches per
account apart from usage batches, at the same rate. Both paths are served with
and without the trailing slash.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from specivo.api.v1.ingest_common import read_body, read_envelope
from specivo.core.agent_activity_ingest import (
    CATEGORIES,
    LEVELS,
    LIMITS,
    MAX_BYTES,
    MAX_RECORDS,
    OPTIONAL_FIELDS,
    SUPPORTED_SCHEMAS,
    batch_validator,
)
from specivo.core.config import get_settings
from specivo.core.database import DbSession
from specivo.core.ingest_contract import MAX_AGE_DAYS
from specivo.core.rate_limit import enforce_rate_limit
from specivo.core.security import get_current_user
from specivo.core.utils import utcnow
from specivo.models.user import User
from specivo.schemas.agent_activity import AgentActivityIngestInfoOut, AgentActivityIngestOut
from specivo.schemas.ai_usage import AiUsageIngestRateLimitOut
from specivo.services.agent_activity_ingest_service import AgentActivityIngestService

router = APIRouter(prefix="/agent-activity", tags=["agent-activity"])
_service = AgentActivityIngestService()

_BATCH_BODY: dict[str, Any] = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "description": (
                    "A batch: {schema, client, records}. The full JSON Schema is "
                    "docs/contracts/agent-activity/v1/batch.schema.json."
                ),
                "required": ["schema", "client", "records"],
            }
        }
    },
}


async def _rate_limit(request: Request, response: Response, user: User) -> None:
    limit = get_settings().ai_usage_ingest_rate_limit_per_minute
    await enforce_rate_limit(request, response, "agent_activity_ingest", limit, 60, identifier=f"user:{user.id}")


@router.get("/ingest", response_model=AgentActivityIngestInfoOut, include_in_schema=False)
@router.get("/ingest/", response_model=AgentActivityIngestInfoOut)
async def ingest_info(current_user: User = Depends(get_current_user)) -> AgentActivityIngestInfoOut:
    """What the activity ingest accepts: versions, limits, the server's clock, levels, categories, optional fields."""
    settings = get_settings()
    return AgentActivityIngestInfoOut(
        versions=list(SUPPORTED_SCHEMAS),
        max_records=MAX_RECORDS,
        max_bytes=MAX_BYTES,
        # Activity older than its retention is refused (``expired``), so the oldest day accepted is the nearer one.
        max_age_days=min(MAX_AGE_DAYS, settings.agent_activity_retention_days or MAX_AGE_DAYS),
        rate_limit=(
            AiUsageIngestRateLimitOut(requests=settings.ai_usage_ingest_rate_limit_per_minute, window_seconds=60)
            if settings.rate_limit_enabled
            else None
        ),
        server_time=utcnow(),
        levels=list(LEVELS),
        categories=list(CATEGORIES),
        limits=dict(LIMITS),
        optional_fields=list(OPTIONAL_FIELDS),
    )


@router.post("/ingest", response_model=AgentActivityIngestOut, include_in_schema=False)
@router.post(
    "/ingest/",
    response_model=AgentActivityIngestOut,
    openapi_extra={"requestBody": _BATCH_BODY},
    responses={
        400: {"description": "invalid_json, invalid_batch or unsupported_schema"},
        413: {"description": "batch_too_large: over 1 MiB or 500 records"},
        429: {"description": "rate_limit_exceeded, with Retry-After"},
    },
)
async def ingest(
    request: Request,
    response: Response,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> AgentActivityIngestOut:
    """Upsert a batch of agent activity records; one result per record (created, updated, unchanged or rejected).

    Each record is the complete summary of one thread x UTC day x issue
    segment, keyed by ``(target user, idempotency_key)`` and anchored to the
    usage entry its ``usage_key`` names. A property above the record's
    ``level`` rejects it. See the contract.
    """
    await _rate_limit(request, response, current_user)
    envelope = read_envelope(
        await read_body(request, MAX_BYTES),
        supported=SUPPORTED_SCHEMAS,
        max_records=MAX_RECORDS,
        validator=batch_validator(),
    )
    results = await _service.ingest(
        db,
        current_user,
        envelope.records,
        api_key_id=getattr(request.state, "api_key_id", None),
        request=request,
    )
    summary = {"received": len(results), "created": 0, "updated": 0, "unchanged": 0, "rejected": 0}
    for result in results:
        summary[result.status] += 1
    return AgentActivityIngestOut.model_validate(
        {
            "schema": envelope.schema,
            "server_time": utcnow(),
            "summary": summary,
            "results": [result.as_dict() for result in results],
            "warnings": [w.as_dict() for w in envelope.warnings],
        }
    )
