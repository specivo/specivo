"""The issues a client's request may be about: the nearest ones by meaning, computed when asked and stored nowhere.

The vectors of the chat's search chunks that hold the request's messages are
compared with the document vectors of the issues of the chat's project. No
model runs: a request whose messages have no vector yet has no suggestions
(``indexed`` false), and without an active embedding model there are none at
all (``available`` false). What the reader may see is part of the search, so
an issue they may not see is not counted, hinted at, or in anybody's way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.conversations import api as conversations
from specivo.core.constants import SIMILAR_LINKS_INDEX_ABOVE
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.schemas.chat_request import SuggestedIssue, SuggestedIssuesOut
from specivo.search import vectors
from specivo.services.entity_link_types import issue_url
from specivo.services.issue_service import IssueService
from specivo.services.link_suggestion_policy import active_model_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

LIMIT = 5


async def suggested_issues(
    session: AsyncSession, chat: conversations.Conversation, request_id: int, reader: User
) -> SuggestedIssuesOut:
    """For *reader*, who may open the chat; the request's own issue is left out."""
    request = await conversations.chat_requests.get(session, chat, request_id)
    model_id = await active_model_id(session)
    if model_id is None:
        return SuggestedIssuesOut(available=False, indexed=False, items=[])
    vector, imported = await conversations.request_vector(session, chat, request, model_id)
    if vector is None:
        return SuggestedIssuesOut(available=True, indexed=False, items=[])
    project = await session.get_one(Project, chat.project_id)
    where = [Issue.project_id == project.id]
    visible = await IssueService().project_visible_issues_clause(session, reader, project)
    if visible is not None:
        where.append(visible)
    if request.issue_id is not None:
        where.append(Issue.id != request.issue_id)
    found = await vectors.nearest_issues(
        session, model_id, project.id, vector, *where, limit=LIMIT, index_above=SIMILAR_LINKS_INDEX_ABOVE
    )
    items = [
        SuggestedIssue(
            ref=issue.display_key, title=issue.subject, url=issue_url(issue.display_key), score=round(score, 4)
        )
        for issue, score in found
    ]
    return SuggestedIssuesOut(available=True, indexed=True, imported=imported, items=items)
