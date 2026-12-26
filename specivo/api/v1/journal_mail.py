"""The original message of a comment that came by e-mail.

``GET /issues/{issue_ref}/journals/{journal_id}/original-message/``: the raw
message the comment was created from, as a download, while it is kept
(``MAIL_IN_RAW_RETENTION_DAYS``). Only for the comment's author and global
administrators, and only for a comment the caller may read; anyone else gets
403, a comment that did not come by mail and a purged file 404. An
author or administrator needs a signed-in browser session (403
``api_key_not_allowed`` otherwise). An administrator opening someone else's
mail is audited (``inbound_message_raw_read``). The logic is
in ``specivo.services.inbound_mail.message_log``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from specivo.api.v1.admin.inbound_mail import raw_response
from specivo.core.database import DbSession
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.services.api_key_scope import is_global_admin
from specivo.services.comment_service import CommentService
from specivo.services.inbound_mail import message_log
from specivo.services.issue_service import IssueService

router = APIRouter(tags=["journals"])


@router.get(
    "/issues/{issue_ref}/journals/{journal_id}/original-message/",
    summary="Download the e-mail a comment was created from (its author or an administrator)",
    response_class=Response,
    responses={
        200: {"content": {"message/rfc822": {}}},
        403: {"description": "A signed-in browser session as the comment's author or an administrator is required"},
        404: {"description": "No such comment, it did not come by e-mail, or the message is no longer kept"},
    },
)
async def download_original_message(
    issue_ref: str,
    journal_id: int,
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: DbSession,
) -> Response:
    """The raw message, never rendered by the browser; an administrator reading another's is audited."""
    issue = await IssueService().get_by_display_key(db, issue_ref, user=current_user)
    journal = await CommentService().get_comment(db, issue, journal_id, current_user)
    raw = await message_log.original_for_journal(
        db, journal.id, reader=current_user, is_admin=is_global_admin(current_user), request=request
    )
    await db.commit()  # the audit row, before the file leaves
    return raw_response(raw, f"comment-{journal.id}.eml")
