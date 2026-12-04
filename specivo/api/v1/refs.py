"""Refs API: check that the refs an answer cites are still visible to the caller, and whether they changed."""

from __future__ import annotations

from datetime import UTC

from fastapi import APIRouter, Depends

from specivo.core.database import DbSession
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.refs import ResolvedRefOut, ResolveRefsIn, ResolveRefsOut
from specivo.services.ref_resolution import resolve_refs

router = APIRouter(prefix="/refs", tags=["refs"])


@router.post("/resolve/", response_model=ResolveRefsOut)
async def resolve(
    data: ResolveRefsIn,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> ResolveRefsOut:
    """For each ref: whether you may open it now, its page, when it last changed and whether that was after ``since``.

    A ref you may not open answers exactly like one that does not exist
    (``visible: false`` and nothing else). Read-only; 200 with one answer per
    ref, in order. 422 for more refs than the limit.
    """
    since = data.since.replace(tzinfo=UTC) if data.since and data.since.tzinfo is None else data.since
    answers = await resolve_refs(db, current_user, data.refs, since)
    return ResolveRefsOut(since=since, items=[ResolvedRefOut.model_validate(a) for a in answers])
