"""The evidence trail of an agent's write: what its agent session searched and read before it.

``GET /api/v1/evidence-trail/?ref=ACME-12#3`` (the ``#`` URL-encoded as ``%23``).
The write must be one the caller may read; a ref that names nothing, or
something the caller may not read, is a 404. A write made in no agent session,
or older than the trail's retention, has no trail (404). Only the person the
agent worked for, project managers and administrators may open a trail (403
otherwise). Rules: ``specivo.services.evidence_trail``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.evidence_trail import EvidenceTrailOut
from specivo.services import evidence_trail

router = APIRouter(prefix="/evidence-trail", tags=["agent-sessions"])


@router.get("/", response_model=EvidenceTrailOut)
async def get_evidence_trail(
    ref: str = Query(
        ...,
        min_length=1,
        max_length=512,
        description=(
            "The write: ACME-12 (the issue's creation), ACME-12#3 (its history entry or comment 3), "
            "wiki:ACME/slug (with version; the newest without), decision:ACME/4"
        ),
    ),
    version: int | None = Query(None, ge=1, le=2_147_483_647, description="A wiki page's version"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> EvidenceTrailOut:
    """The searches, reads and earlier writes the write's agent session made before it, newest first.

    Starts after the session's previous write to the same item (that write is
    the oldest entry, ``boundary``), at most 50 entries. Steps naming what you
    may not see now are left out (``hidden``, never a count).
    """
    write = await evidence_trail.open_trail(db, current_user, ref, version)
    return EvidenceTrailOut.of(await evidence_trail.read(db, current_user, write))
