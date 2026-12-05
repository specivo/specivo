"""Who knows about an issue, a wiki page or a topic (``specivo.services.who_knows``)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.who_knows import WhoKnowsOut
from specivo.services.entity_link_nodes import HubReader
from specivo.services.project_service import ProjectService
from specivo.services.who_knows import WHO_KNOWS_MAX_LIMIT, who_knows

router = APIRouter(tags=["links"])


@router.get("/projects/{project_key}/who-knows/", response_model=WhoKnowsOut)
async def get_who_knows(
    project_key: str,
    ref: str | None = Query(None, description="An issue (ACME-12) or wiki page (wiki:ACME/slug) of the project"),
    q: str | None = Query(None, max_length=500, description="A topic, searched in the project (instead of ref)"),
    limit: int = Query(5, ge=1, le=WHO_KNOWS_MAX_LIMIT, description="People at most"),
    include_assignee: bool = Query(True, description="Count the assignee (weight 3) besides the people edges"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> WhoKnowsOut:
    """People who know about an issue, a wiki page or a topic, best first, each with the items that show it.

    With ``ref``: the item and its neighbours over links, relations and parent/child; with ``q``: the
    project's top search hits. A person scores the weights of their edges to those items (assignee 3,
    author 2, wiki editor 2, commenter 1, time logger 1), counting only the people edges the project switched
    on (``graph_people_edges``) and only what you may see. 404 for a ref you may not see or a project you
    cannot reach; 422 ``people_edges_off`` when the project shows no people edges and ``include_assignee``
    is false.
    """
    try:
        project = await ProjectService().get_readable_by_key(db, project_key.upper(), current_user)
    except NotFoundError:
        raise NotFoundError("Project not found") from None
    hubs = HubReader(db, current_user)
    if not (await hubs.issues_readable(project.id) or await hubs.wiki_readable(project.id)):
        raise NotFoundError("Project not found")
    answer = await who_knows(
        db, current_user, project, ref=ref, query=q, limit=limit, include_assignee=include_assignee
    )
    return WhoKnowsOut.model_validate(answer.as_dict())
