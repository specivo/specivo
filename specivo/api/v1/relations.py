"""Relations API — list, create, change the delay of, and delete issue relations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.rate_limit import rate_limit
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.relation import RelationCreate, RelationDelayUpdate, RelationOut, RelationUpdateOut
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from specivo.services.permission_service import Permission, check_permission
from specivo.services.relation_service import RelationService
from specivo.services.scheduling_requests import conflicts_out
from specivo.services.scheduling_service import SchedulingService

router = APIRouter(tags=["relations"])
_issue_service = IssueService()
_relation_service = RelationService()
_journal_service = JournalService()


@router.get(
    "/issues/{issue_ref}/relations/",
    response_model=list[RelationOut],
)
async def list_relations(
    issue_ref: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[RelationOut]:
    """List all relations for an issue.

    Relation types are shown relative to the queried issue:
    if the issue is the target of a ``blocks`` relation, it is shown as
    ``blocked``.
    """
    issue = await _issue_service.get_by_display_key(db, issue_ref, user=current_user)
    rows = await _relation_service.list_for_issue(db, issue, current_user)
    return [RelationOut(**row) for row in rows]


@router.post(
    "/issues/{issue_ref}/relations/",
    response_model=RelationOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_relation(
    issue_ref: str,
    data: RelationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RelationOut:
    """Create a relation from the given issue to ``issue_to_key``.

    The caller must see both issues and hold ``manage_issue_relations`` in the
    project of the issue named in the path, as the MCP tool requires. A
    service account working for a person is refused unless that person holds
    it in the project of each issue.
    """
    issue_from = await _issue_service.get_by_display_key(db, issue_ref, user=current_user)
    if not await check_permission(current_user, issue_from.project_id, Permission.MANAGE_ISSUE_RELATIONS, db):
        raise PermissionDeniedError("You do not have permission to manage relations in this project")

    try:
        issue_to = await _issue_service.get_by_display_key(db, data.issue_to_key, user=current_user)
    except NotFoundError:
        raise NotFoundError(f"Issue {data.issue_to_key!r} not found")  # noqa: B904

    relation = await _relation_service.create(
        session=db,
        issue_from=issue_from,
        issue_to=issue_to,
        relation_type=data.relation_type,
        delay=data.delay,
        actor=current_user,
    )

    # Build the response from the persisted relation
    rows = await _relation_service.list_for_issue(db, issue_from, current_user)
    for row in rows:
        if row["id"] == relation.id:
            await db.commit()  # commit before response to avoid reload race condition
            return RelationOut(**row)

    # Fallback: construct directly from the stored relation
    await db.commit()  # commit before response to avoid reload race condition
    from_key = issue_from.display_key
    to_key = issue_to.display_key
    return RelationOut(
        id=relation.id,
        issue_from_key=from_key,
        issue_to_key=to_key,
        relation_type=relation.relation_type,
        delay=relation.delay,
    )


@router.patch("/relations/{relation_id}/", response_model=RelationUpdateOut)
async def update_relation_delay(
    relation_id: int,
    data: RelationDelayUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RelationUpdateOut:
    """Change the ``delay`` (days) of a ``precedes`` relation; recorded in both issues' history.

    Who may: as for deleting it (both issues visible, else 404;
    ``manage_issue_relations`` in the project of either, else 403). Another
    relation type is 422. Nothing moves; ``schedule_conflicts`` lists what
    the new delay leaves broken (``POST /scheduling/preview/`` plans the fix).
    """
    relation = await _relation_service.update_delay(db, relation_id, data.delay, current_user)
    issue_from = await _issue_service.get_by_id(db, relation.issue_from_id, user=current_user)
    conflicts = await SchedulingService().conflicts(db, current_user, [relation.issue_from_id, relation.issue_to_id])
    row = next(
        r for r in await _relation_service.list_for_issue(db, issue_from, current_user) if r["id"] == relation.id
    )
    await db.commit()  # commit before response to avoid reload race condition
    return RelationUpdateOut(**row, schedule_conflicts=conflicts_out(conflicts))


@router.delete(
    "/relations/{relation_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_relation(
    relation_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
    _rl: None = Depends(rate_limit("relation_delete", max_requests=30, window_seconds=60)),
) -> None:
    """Delete a relation by its ID.

    The caller must see both linked issues and hold ``manage_issue_relations``
    on at least one of their projects. A relation to an issue the caller
    cannot see answers 404, like one that does not exist.
    """
    await _relation_service.delete(db, relation_id, current_user)
