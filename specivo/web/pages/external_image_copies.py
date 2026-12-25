"""Serve Specivo's copy of an image from another site (copy mode of the external images setting).

``GET /external-images/<key>/?u=<url>``: *key* must be the HMAC of *u*
(:mod:`specivo.services.external_image_keys`), so only a reader who saw a page
holding the image can ask for it. The answer is the stored file with the
type its bytes were sniffed as, never one a remote server named, plus
headers that keep a browser from treating it as anything but an image.

No copy yet: the URL is recorded (never fetched here; the beat dispatcher
hands it to the worker within a minute), and the answer is a 404 that the
page turns into the placeholder. New URLs are admitted more slowly than the
dispatcher drains them, per reader and in all, and within the caps of
waiting URLs per reader, per host and in all.
Every refusal (wrong key, not signed in, copy mode off) is the same 404.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.database import DB_SESSION
from specivo.core.rate_limit import RateLimiter, _get_client_ip
from specivo.core.security import has_credentials
from specivo.services.external_image_copies import (
    IMAGE_EXTENSIONS,
    copy_path,
    copy_unusable,
    find_copy,
    mark_seen,
    request_copy,
    room_for_new_url,
)
from specivo.services.external_image_fetch import CopyStatus
from specivo.services.external_image_keys import ROUTE_PREFIX, copy_key, is_key, key_matches
from specivo.services.external_images import ExternalImagesMode, current_policy, external_target, own_origin
from specivo.web.deps import get_web_reader

router = APIRouter(tags=["web-external-images"], include_in_schema=False)

#: Longest source URL the route accepts (a Markdown image URL is rarely past a few hundred characters).
MAX_URL_LENGTH = 2048
#: New image URLs one reader may have recorded per minute; below the dispatcher's drain rate.
NEW_URLS_PER_MINUTE = 5


def _not_found() -> Response:
    return Response(status_code=404, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


def _valid_request(key: str, url: str) -> bool:
    policy = current_policy()
    if policy.mode is not ExternalImagesMode.COPY or not is_key(key) or not url or len(url) > MAX_URL_LENGTH:
        return False
    target = external_target(url, own_origin())
    return bool(target) and target == url and not policy.allows(url) and key_matches(key, url)


def all_new_urls_per_minute() -> int:
    """New image URLs the whole instance admits per minute: the dispatcher's drain rate."""
    return get_settings().external_image_copy_batch


def _requester(request: Request, reader: object) -> str:
    """Who asks: the user, or for a visitor without an account a keyed hash of the address (never the address)."""
    if has_credentials(request):
        return f"user:{getattr(reader, 'id', '')}"
    return f"ip:{copy_key('requester-ip:' + _get_client_ip(request))[:32]}"


async def _may_record(requester: str, url: str, db: AsyncSession) -> bool:
    """Whether a URL seen for the first time may be recorded (and so fetched) now.

    Anyone who can render Markdown (the preview needs no saved text) can mint
    keys for URLs of their choosing. So new URLs are held under the caps of
    waiting URLs (per reader, per host, in all), and admitted per reader and in
    all more slowly than the dispatcher drains them.
    """
    if not await room_for_new_url(db, requester, url):
        return False
    reader_ok, _remaining, _retry = await RateLimiter("external-image-copy", NEW_URLS_PER_MINUTE, 60).check(requester)
    if not reader_ok:
        return False
    all_ok, _remaining, _retry = await RateLimiter("external-image-copy-all", all_new_urls_per_minute(), 60).check(
        "all"
    )
    return all_ok


def _image(key: str, content_type: str) -> FileResponse:
    return FileResponse(
        copy_path(key),
        media_type=content_type,
        headers={
            "Content-Disposition": f'inline; filename="external-image.{IMAGE_EXTENSIONS[content_type]}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=86400",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


@router.get(ROUTE_PREFIX + "{key}/")
async def external_image_copy(
    request: Request,
    key: str,
    u: str = "",
    reader: object | None = Depends(get_web_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The copy of image *u*, or 404 while there is none (recorded on the first ask)."""
    if reader is None or not _valid_request(key, u):
        return _not_found()
    copy = await find_copy(db, key)
    if copy is not None and copy.status == CopyStatus.OK.value:
        if not await copy_unusable(db, copy) and copy.content_type is not None:
            await mark_seen(db, copy)
            await db.commit()
            return _image(key, copy.content_type)
        await db.commit()  # set back to pending: the dispatcher copies it again
        return _not_found()
    if copy is None:
        requester = _requester(request, reader)
        if await _may_record(requester, u, db):
            await request_copy(db, key, u, requester)
            await db.commit()
    return _not_found()
