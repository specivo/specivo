"""Admin workflow API — CRUD for transitions and field rules.

An API key cannot widen the workflow of a role its own account, an agent of its
person or an administrator agent holds: adding a transition and adding or
deleting a field rule answer 403 ``api_key_not_allowed`` (``key_self_grant``).
Deleting a transition narrows the role and stays key-accessible, except the
last transition of the instance: with none left every transition is allowed to
everyone (``key_access_widening``).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.schemas.workflow import (
    BulkTransitionReplace,
    FieldRuleCreate,
    FieldRuleOut,
    TransitionCreate,
    TransitionOut,
)
from specivo.services.key_access_widening import refuse_key_widening_access
from specivo.services.key_self_grant import refuse_key_widening_role_workflow
from specivo.services.workflow_service import WorkflowService

router = APIRouter(tags=["admin"])
_service = WorkflowService()


async def _refuse_key_widening(request: Request, db: AsyncSession, caller: User, role_id: int) -> None:
    await refuse_key_widening_role_workflow(
        db, api_key_id=getattr(request.state, "api_key_id", None), caller=caller, role_id=role_id
    )


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


@router.get(
    "/admin/workflows/transitions/",
    response_model=list[TransitionOut],
)
async def list_transitions(
    tracker_id: int | None = Query(default=None),
    role_id: int | None = Query(default=None),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[TransitionOut]:
    """List workflow transitions (admin only)."""
    transitions = await _service.list_transitions(db, tracker_id=tracker_id, role_id=role_id)
    return [TransitionOut.model_validate(t) for t in transitions]


@router.post(
    "/admin/workflows/transitions/",
    response_model=TransitionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_transition(
    request: Request,
    data: TransitionCreate,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> TransitionOut:
    """Create a workflow transition (admin only; a key may not widen a role it holds)."""
    await _refuse_key_widening(request, db, current_user, data.role_id)
    transition = await _service.create_transition(db, data)
    return TransitionOut.model_validate(transition)


@router.delete(
    "/admin/workflows/transitions/{transition_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_transition(
    transition_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Delete a workflow transition (admin only; a key may not delete the last one of the instance)."""
    refuse_key_widening_access(current_user, widening=await _service.delete_empties_workflow(db, transition_id))
    await _service.delete_transition(db, transition_id)


@router.put(
    "/admin/workflows/transitions/bulk/",
    response_model=list[TransitionOut],
)
async def bulk_replace_transitions(
    request: Request,
    data: BulkTransitionReplace,
    tracker_id: int = Query(),
    role_id: int = Query(),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[TransitionOut]:
    """Replace all transitions for tracker+role (admin only; a key may only remove from a role it holds)."""
    if await _service.adds_transitions(db, tracker_id, role_id, data.transitions):
        await _refuse_key_widening(request, db, current_user, role_id)
    empties = await _service.bulk_empties_workflow(db, tracker_id, role_id, data.transitions)
    refuse_key_widening_access(current_user, widening=empties)
    transitions = await _service.bulk_replace_transitions(db, tracker_id, role_id, data.transitions)
    return [TransitionOut.model_validate(t) for t in transitions]


# ---------------------------------------------------------------------------
# Field Rules
# ---------------------------------------------------------------------------


@router.get(
    "/admin/workflows/field-rules/",
    response_model=list[FieldRuleOut],
)
async def list_field_rules(
    tracker_id: int | None = Query(default=None),
    role_id: int | None = Query(default=None),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[FieldRuleOut]:
    """List workflow field rules (admin only)."""
    rules = await _service.list_field_rules(db, tracker_id=tracker_id, role_id=role_id)
    return [FieldRuleOut.model_validate(r) for r in rules]


@router.post(
    "/admin/workflows/field-rules/",
    response_model=FieldRuleOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_field_rule(
    request: Request,
    data: FieldRuleCreate,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> FieldRuleOut:
    """Create a workflow field rule (admin only; a key may not write one on a role it holds)."""
    await _refuse_key_widening(request, db, current_user, data.role_id)
    rule = await _service.create_field_rule(db, data)
    return FieldRuleOut.model_validate(rule)


@router.delete(
    "/admin/workflows/field-rules/{rule_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_field_rule(
    request: Request,
    rule_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Delete a workflow field rule (admin only; a key may not lift a rule on a role it holds)."""
    await _refuse_key_widening(request, db, current_user, await _service.field_rule_role_id(db, rule_id))
    await _service.delete_field_rule(db, rule_id)
