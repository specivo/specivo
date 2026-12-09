"""Scheduling API: preview and apply date changes that cascade along ``precedes`` relations.

``POST /scheduling/preview/`` plans the changes and writes nothing;
``POST /scheduling/apply/`` writes exactly what the preview showed, given its
``plan_token``. The rules, permissions and errors are those of
:mod:`specivo.services.scheduling_service`; a plan lists only issues the
caller may see, and a preview shows nothing that depends on the others
(``may_move``, ``hidden_affected``).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response

from specivo.core.database import DbSession
from specivo.core.rate_limit import enforce_rate_limit
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.scheduling import ScheduleApplyIn, SchedulePlanOut, SchedulePreviewIn
from specivo.services import scheduling_requests
from specivo.services.scheduling_requests import (
    APPLY_RATE_LIMIT,
    PREVIEW_RATE_LIMIT,
    RequestedChange,
    requested_changes,
)

router = APIRouter(prefix="/scheduling", tags=["scheduling"])

_ERRORS = (
    "Errors: 404 `not_found` for an issue you may not see; 403 `permission_denied` without `edit_issues` on a "
    "requested issue (`on_behalf_of_not_permitted` when the person an agent works for lacks it); 422 "
    "`validation_error` (bad dates, start after due, dates past the calendar), `scheduling_cycle`, "
    "`cascade_too_large`; 409 `conflict_lock_version` when a change names a `lock_version` the issue no longer has; "
    "429 when called too often."
)

# The buckets are per user and shared with the web dialog and the MCP tool (scheduling_requests).


async def limit_per_user(request: Request, response: Response, user: User, limit: tuple[str, int, int]) -> None:
    """Count this call in *user*'s bucket of *limit* (key, calls, seconds); 429 when over."""
    request.state.rate_limit_user_id = user.id
    await enforce_rate_limit(request, response, *limit)


def _requested(data: SchedulePreviewIn) -> list[RequestedChange]:
    return requested_changes(data.changes)


@router.post(
    "/preview/", response_model=SchedulePlanOut, description=f"Plan date changes; nothing is written. {_ERRORS}"
)
async def preview_schedule(
    data: SchedulePreviewIn,
    request: Request,
    response: Response,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> SchedulePlanOut:
    """Plan the changes: the moves of every follower, what blocks them, the conflicts left, and a ``plan_token``."""
    await limit_per_user(request, response, current_user, PREVIEW_RATE_LIMIT)
    plan = await scheduling_requests.preview(db, current_user, _requested(data), data.mode)
    return await scheduling_requests.plan_out(db, plan, applied=False)


@router.post(
    "/apply/",
    response_model=SchedulePlanOut,
    description=(
        "Apply the changes a preview returned, with its `plan_token`; all or nothing. 409 `plan_changed` when the "
        "issues changed since the preview (preview again), 403 `cascade_blocked` while anything is blocked or an "
        "issue you may not see would have to move (`details.hidden_blocked`). " + _ERRORS
    ),
)
async def apply_schedule(
    data: ScheduleApplyIn,
    request: Request,
    response: Response,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> SchedulePlanOut:
    """Write the plan of the changes when it still has ``plan_token``; returns what was written."""
    await limit_per_user(request, response, current_user, APPLY_RATE_LIMIT)
    plan = await scheduling_requests.apply(db, current_user, _requested(data), data.mode, data.plan_token)
    out = await scheduling_requests.plan_out(db, plan, applied=True)
    await db.commit()  # commit before response to avoid reload race condition
    return out
