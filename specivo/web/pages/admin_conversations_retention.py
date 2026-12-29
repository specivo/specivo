"""Administration → Conversations → Retention and storage: what is kept, what goes next, what holds it back.

``GET /admin/conversations/retention/`` changes nothing. The settings come
from the environment. The next run is worked out by the code that runs it
(``conversation_retention.preview``).
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response

from specivo.core.config import get_settings
from specivo.services import conversation_partitions, conversation_retention
from specivo.web.pages.admin_conversations import SECTION, AdminPage, render

router = APIRouter(tags=["web-admin"], include_in_schema=False)


@router.get(SECTION + "retention/", response_class=HTMLResponse)
async def retention_page(page: AdminPage) -> Response:
    context = {
        "plan": await conversation_retention.preview(page.db),
        "embeddings": get_settings().conversation_embeddings,
        "holds": await conversation_retention.holds(page.db, page.user),
        "health": await conversation_partitions.recent_status(page.db),
        "conversation_partitions": await conversation_partitions.overview(page.db),
    }
    return await render(page, "conversations_retention.html", "retention", context)
