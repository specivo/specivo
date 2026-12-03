"""Attachments API — upload, download, delete file attachments."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.attachment import AttachmentOut, AttachmentUpdateSchema
from specivo.schemas.common import IdName
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_media_access import attachment_media_file
from specivo.services.meeting_media_types import served_as

router = APIRouter(tags=["attachments"])
_service = AttachmentService()

_ALLOWED_CONTAINER_TYPES: frozenset[str] = frozenset({"Issue", "WikiPage", "Journal"})


async def _check_container_access(db: AsyncSession, user: User, container_type: str, container_id: int) -> None:
    """Verify that the user may open attachments of the container entity. Raises 404 otherwise.

    A hidden container answers exactly like a missing one, so private issues
    and wikis the user cannot read are not disclosed.
    """
    if not await _service.can_view_container(db, user, container_type, container_id):
        raise NotFoundError(f"{container_type} {container_id} not found")


def _attachment_out(attachment, author_name: str | None = None) -> AttachmentOut:
    """Build AttachmentOut from an Attachment with eagerly-loaded author."""
    name = author_name or attachment.author.display_name
    return AttachmentOut(
        id=attachment.id,
        container_type=attachment.container_type,
        container_id=attachment.container_id,
        filename=attachment.filename,
        disk_filename=attachment.disk_filename,
        content_type=attachment.content_type,
        filesize=attachment.filesize,
        description=attachment.description,
        content_hash=attachment.content_hash,
        author=IdName(id=attachment.author_id, name=name),
        created_at=attachment.created_at,
        updated_at=attachment.updated_at,
    )


@router.post(
    "/attachments/",
    response_model=AttachmentOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_attachment(
    request: Request,
    file: UploadFile,
    container_type: str = Form(...),
    container_id: int = Form(...),
    description: str | None = Form(default=None),
    journal_id: int | None = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> AttachmentOut:
    """Upload a file attachment to a container entity.

    ``container_type``: ``"Issue"``, ``"WikiPage"``, or ``"Journal"``
    ``container_id``: the ID of the target entity

    The container must be one you may open (404 otherwise) and change
    (403 otherwise): ``edit_issues`` or ``add_issue_notes`` on an issue, or
    ``add_issues`` on one you created; ``manage_wiki`` on a wiki page;
    ``edit_notes``, or ``edit_own_notes`` on your own comment.

    A file attached to an issue is recorded in the issue's history. Pass
    ``journal_id`` to record it with your own edit or comment it came with
    (the comment's id), or with the earlier files of the same batch (the
    ``journal_id`` the first upload returned). Without it, or once another
    entry has been recorded since, the file gets an entry of its own.
    """
    if container_type not in _ALLOWED_CONTAINER_TYPES:
        allowed = ", ".join(sorted(_ALLOWED_CONTAINER_TYPES))
        raise AppError(
            code="validation_error",
            message=f"Invalid container_type {container_type!r}. Must be one of: {allowed}",
            status_code=422,
        )

    await _check_container_access(db, current_user, container_type, container_id)
    if not await _service.can_attach_to_container(db, current_user, container_type, container_id):
        raise PermissionDeniedError(_("You do not have permission to add files here."))

    try:
        uploaded = await _service.upload(
            session=db,
            container_type=container_type,
            container_id=container_id,
            file=file,
            author=current_user,
            description=description,
            request=request,
            journal_id=journal_id,
        )
    except ValueError as exc:
        raise AppError(
            code="validation_error",
            message=str(exc),
            status_code=422,
        ) from exc

    await db.commit()  # commit before response to avoid reload race condition
    out = _attachment_out(uploaded.attachment, author_name=current_user.display_name)
    out.journal_id = uploaded.journal.id if uploaded.journal is not None else None
    return out


@router.get("/attachments/{attachment_id}/", response_model=AttachmentOut)
async def get_attachment(
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> AttachmentOut:
    """Get attachment metadata by ID."""
    attachment = await _service.get_visible(db, attachment_id, current_user)
    return _attachment_out(attachment)


#: Headers of every served file, so an uploaded file can never act as a page of this origin:
#: a polyglot (valid audio and valid HTML at once) opened directly runs in a sandbox with nothing
#: allowed, and other sites cannot embed it. ``X-Content-Type-Options: nosniff`` comes with every
#: response from ``RequestIDMiddleware``; the middleware keeps this CSP instead of the page one.
FILE_HEADERS: dict[str, str] = {
    "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
}


@router.get("/attachments/{attachment_id}/download/")
async def download_attachment(
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> FileResponse:
    """Download an attachment file; HTTP range requests (``Range: bytes=...``) answer 206.

    A meeting's recording is served inline (for ``<audio>``/``<video>``) as
    the type sniffed from its content at upload, and only while that is an
    allowed media type and the file the meeting plays (its audio copy once
    converted); the upload kept besides it is for administrators, as a
    download. Every other file is served as a download.
    """
    attachment = await _service.get_visible(db, attachment_id, current_user)

    file_path, content_type = await _service.download(attachment_id, db)
    content_type, disposition = served_as(attachment.container_type, content_type)
    if disposition == "inline":
        served = await attachment_media_file(db, current_user, attachment)
        if served is None or not served.inline:
            disposition = "attachment"

    # Let Starlette's FileResponse handle Content-Disposition encoding
    # (RFC 5987) — avoids header injection from filenames with quotes.
    return FileResponse(
        path=str(file_path),
        media_type=content_type,
        filename=attachment.filename,
        content_disposition_type=disposition,
        headers=FILE_HEADERS,
    )


@router.get(
    "/attachments/{attachment_id}/thumbnail/",
    response_class=FileResponse,
    responses={200: {"content": {"image/webp": {}}, "description": "A WebP preview of the image."}},
)
async def attachment_thumbnail(
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> FileResponse:
    """Return a small WebP preview of an image attachment.

    The longest side is at most 320 pixels. It is made on first request and
    cached. Answers 404 for a file you may not open, for one that is not a
    PNG, JPEG, GIF or WebP image, and for an image that cannot be decoded or
    is too large to preview.
    """
    attachment = await _service.get_visible(db, attachment_id, current_user)
    path = await _service.thumbnail(attachment)
    # A preview Specivo itself encoded, so it is safe to show inline.
    return FileResponse(
        path=str(path),
        media_type="image/webp",
        headers={"Cache-Control": "private, max-age=86400", **FILE_HEADERS},
    )


@router.delete("/attachments/{attachment_id}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_attachment(
    request: Request,
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Delete an attachment.

    The file must be one you may open (404 otherwise) and change (403
    otherwise): your own file while you may still add files to its container,
    or anyone's with ``edit_issues`` on an issue, ``manage_wiki`` on a wiki
    page, or ``edit_notes`` on a comment. Removing a file from an issue is
    recorded in the issue's history.
    """
    attachment = await _service.get_visible(db, attachment_id, current_user)
    if not await _service.can_change_attachment(db, current_user, attachment):
        raise PermissionDeniedError(_("You do not have permission to change this file."))

    await _service.delete(db, attachment, user=current_user, request=request)


@router.patch("/attachments/{attachment_id}/", response_model=AttachmentOut)
async def update_attachment(
    request: Request,
    attachment_id: int,
    payload: AttachmentUpdateSchema,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> AttachmentOut:
    """Update an attachment's description and/or metadata.

    Takes the same rights as deleting it (see ``DELETE /attachments/{id}/``).

    Re-indexes the attachment for search and logs the change to the audit trail.
    When ``metadata`` is provided, it is validated via ``AttachmentMetadata``
    Pydantic model and stored as JSONB.
    """
    attachment = await _service.get_visible(db, attachment_id, current_user)
    if not await _service.can_change_attachment(db, current_user, attachment):
        raise PermissionDeniedError(_("You do not have permission to change this file."))

    # Capture author name before flush expires the eagerly-loaded relationship
    author_name = attachment.author.display_name

    # Update metadata if provided in payload
    if payload.metadata is not None:
        attachment.file_metadata = payload.metadata.model_dump(mode="json")

    # Update description only if explicitly provided
    if payload.description is not None:
        attachment = await _service.update_description(
            session=db,
            attachment=attachment,
            new_description=payload.description,
            user=current_user,
            request=request,
        )
    else:
        # Only metadata changed: flushing re-indexes it (see search_index_service)
        if payload.metadata is not None:
            await db.flush()
            await db.refresh(attachment)

    return _attachment_out(attachment, author_name=author_name)
