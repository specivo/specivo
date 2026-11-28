"""AI usage ingest API, contract v1 (``docs/contracts/ai-usage/v1/README.md``).

- ``GET /ai-usage/ingest``: the versions, limits, server time, known tools, currencies,
  ``issue_ref_source`` values and the optional record fields the server accepts.
- ``POST /ai-usage/ingest``: a batch of usage records, upserted one by one.

The POST answers 200 with one result per record whenever the envelope is
readable, even when every record was rejected. Envelope problems are 400
(``invalid_json``, ``invalid_batch``, ``unsupported_schema``), a body over
1 MiB or 500 records is 413 (``batch_too_large``), and too many batches from
one account are 429 with ``Retry-After``. Both paths are served with and
without the trailing slash: reporters post to the contract's URL as written.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select

from specivo.api.v1.ingest_common import read_body, read_envelope
from specivo.core.ai_usage_ingest import (
    ISSUE_REF_METHODS,
    MAX_AGE_DAYS,
    MAX_BYTES,
    MAX_RECORDS,
    OPTIONAL_FIELDS,
    SUPPORTED_SCHEMAS,
    batch_validator,
)
from specivo.core.config import get_settings
from specivo.core.database import DbSession
from specivo.core.rate_limit import enforce_rate_limit
from specivo.core.security import get_current_user
from specivo.core.utils import utcnow
from specivo.models.currency import Currency
from specivo.models.user import User
from specivo.schemas.ai_usage import AiUsageIngestInfoOut, AiUsageIngestOut, AiUsageIngestRateLimitOut
from specivo.services.ai_subscription_service import AiToolService
from specivo.services.ai_usage_ingest_service import AiUsageIngestService

router = APIRouter(prefix="/ai-usage", tags=["ai-usage"])
_service = AiUsageIngestService()

_BATCH_BODY: dict[str, Any] = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "description": (
                    "A batch: {schema, client, records}. The full JSON Schema is "
                    "docs/contracts/ai-usage/v1/batch.schema.json."
                ),
                "required": ["schema", "client", "records"],
            }
        }
    },
}


async def _rate_limit(request: Request, response: Response, user: User) -> None:
    limit = get_settings().ai_usage_ingest_rate_limit_per_minute
    await enforce_rate_limit(request, response, "ai_usage_ingest", limit, 60, identifier=f"user:{user.id}")


@router.get("/ingest", response_model=AiUsageIngestInfoOut, include_in_schema=False)
@router.get("/ingest/", response_model=AiUsageIngestInfoOut)
async def ingest_info(db: DbSession, current_user: User = Depends(get_current_user)) -> AiUsageIngestInfoOut:
    """What the ingest endpoint accepts: versions, limits, the server's clock, tools, currencies and optional fields."""
    settings = get_settings()
    tools = await AiToolService().list_tools(db)
    currencies = (await db.execute(select(Currency.code).order_by(Currency.code))).scalars().all()
    return AiUsageIngestInfoOut(
        versions=list(SUPPORTED_SCHEMAS),
        max_records=MAX_RECORDS,
        max_bytes=MAX_BYTES,
        max_age_days=MAX_AGE_DAYS,
        rate_limit=(
            AiUsageIngestRateLimitOut(requests=settings.ai_usage_ingest_rate_limit_per_minute, window_seconds=60)
            if settings.rate_limit_enabled
            else None
        ),
        server_time=utcnow(),
        tools=[tool.slug for tool in tools],
        currencies=list(currencies),
        issue_ref_sources=list(ISSUE_REF_METHODS),
        optional_fields=list(OPTIONAL_FIELDS),
    )


@router.post("/ingest", response_model=AiUsageIngestOut, include_in_schema=False)
@router.post(
    "/ingest/",
    response_model=AiUsageIngestOut,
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
) -> AiUsageIngestOut:
    """Upsert a batch of AI usage records; one result per record (created, updated, unchanged or rejected).

    Each record is the full totals of one session x model x UTC-day bucket,
    keyed by ``(target user, idempotency_key)``: a replay replaces the totals.
    Authorization, attribution and costs are per record; see the contract.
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
        client_name=envelope.client_name,
        client_version=envelope.client_version,
        api_key_id=getattr(request.state, "api_key_id", None),
        request=request,
    )
    summary = {"received": len(results), "created": 0, "updated": 0, "unchanged": 0, "rejected": 0}
    for result in results:
        summary[result.status] += 1
    return AiUsageIngestOut.model_validate(
        {
            "schema": envelope.schema,
            "server_time": utcnow(),
            "summary": summary,
            "results": [result.as_dict() for result in results],
            "warnings": [w.as_dict() for w in envelope.warnings],
        }
    )
