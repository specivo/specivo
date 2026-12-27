"""The files under issue comments: tiles for the activity feed and the composer's limits."""

from __future__ import annotations

from pathlib import PurePath
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.core.config import get_settings
from specivo.services.attachment_service import ALLOWED_CONTENT_TYPES, AttachmentService
from specivo.services.comment_service import MAX_FILES_PER_COMMENT, CommentService

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.attachment import Attachment
    from specivo.models.journal import Journal
    from specivo.models.user import User

_attachments = AttachmentService()
_comments = CommentService()

# File extension -> colour class of the ``.file-icon`` badge, as the
# attachments component (frontend/js/components/attachments.js) maps them.
_ICON_CLASSES: dict[str, str] = {
    "pdf": "pdf",
    "doc": "doc",
    "docx": "doc",
    "xls": "xls",
    "xlsx": "xls",
    "csv": "xls",
    "zip": "zip",
    "gz": "zip",
    "tar": "zip",
    "7z": "zip",
    "rar": "zip",
    "txt": "txt",
    "md": "txt",
    "json": "txt",
    "yml": "txt",
    "yaml": "txt",
}


def attachment_tile(attachment: Attachment) -> dict[str, Any]:
    """What a tile shows for one file: a thumbnail for an image, else a badge with the extension."""
    ext = PurePath(attachment.filename).suffix.lstrip(".").lower()
    return {
        "id": attachment.id,
        "filename": attachment.filename,
        "filesize": attachment.filesize,
        "created_at": attachment.created_at,
        "is_image": AttachmentService.has_thumbnail(attachment),
        "download_url": AttachmentService.download_url(attachment.id),
        "thumbnail_url": AttachmentService.thumbnail_url(attachment.id),
        "ext_label": ext[:4].upper(),
        "icon_class": _ICON_CLASSES.get(ext, "generic"),
    }


def composer_limits() -> dict[str, Any]:
    """The limits the comment composer checks a file against before sending it."""
    return {
        "maxBytes": get_settings().attachment_max_size_mb * 1024 * 1024,
        "maxFiles": MAX_FILES_PER_COMMENT,
        "allowedTypes": sorted(ALLOWED_CONTENT_TYPES),
    }


async def comment_files_context(
    db: AsyncSession, user: User, project_id: int, journals: Sequence[Journal]
) -> dict[str, Any]:
    """Template context for the comments in *journals* (of one issue in *project_id*).

    ``comment_files`` maps a journal id to its tiles (files *user* may open),
    ``editable_comment_ids`` holds the comments *user* may edit,
    ``attach_blocked_ids`` those of them *user* may not add files to (a
    private note, for anyone but an admin), ``comment_limits`` the
    composer's limits, ``forge_comment_label`` the name of the forge the
    issue's mirrored entries come from (None without one), ``mail_comment_ids`` the comments that came by e-mail
    and ``mail_original_ids`` those whose original message *user* may
    download (their author or a global administrator, while it is kept).
    """
    files = await _attachments.comment_attachments(db, journals, user)
    comments = [j for j in journals if (j.notes or "").strip() or j.id in files]
    return {
        "comment_files": {jid: [attachment_tile(a) for a in atts] for jid, atts in files.items()},
        "editable_comment_ids": await _comments.editable_ids(db, user, project_id, comments),
        "attach_blocked_ids": {j.id for j in comments if not CommentService.can_add_files(user, j)},
        "comment_limits": composer_limits(),
        "forge_comment_label": await _forge_label(db, comments),
        **await _mail_comments(db, user, comments),
    }


async def _forge_label(db: AsyncSession, comments: Sequence[Journal]) -> str | None:
    """The forge the mirrored entries among *comments* (of one issue) come from; no query without any."""
    from specivo.hooks.providers import provider_label
    from specivo.models.issue_mirror import MirroredIssue
    from specivo.models.journal import JOURNAL_SOURCE_FORGE

    issue_id = next((j.issue_id for j in comments if j.source == JOURNAL_SOURCE_FORGE), None)
    if issue_id is None:
        return None
    provider = await db.scalar(select(MirroredIssue.provider).where(MirroredIssue.issue_id == issue_id))
    return provider_label(provider) if provider else None


async def _mail_comments(db: AsyncSession, user: User, comments: Sequence[Journal]) -> dict[str, set[int]]:
    """The comments that came by e-mail, and those whose original *user* may download (one query at most)."""
    from specivo.services.api_key_scope import is_global_admin
    from specivo.services.inbound_mail.message_log import originals_kept

    mailed = {j.id for j in comments if j.source == "email"}
    if getattr(user, "is_anonymous", False):
        return {"mail_comment_ids": mailed, "mail_original_ids": set()}
    admin = is_global_admin(user)
    readable = [j.id for j in comments if j.id in mailed and (admin or j.user_id == user.id)]
    return {"mail_comment_ids": mailed, "mail_original_ids": await originals_kept(db, readable)}
