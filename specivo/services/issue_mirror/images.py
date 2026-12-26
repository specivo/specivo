"""Ask for Specivo's copies of the images in a mirrored issue's description, once the issue is committed.

In the ``copy`` mode of the external images setting an image from another
site loads from Specivo's copy, which is normally recorded the first time a
reader's browser asks for it. A mirrored issue's images are recorded when the
mirror creates the issue instead, so the copies are ready before anyone
reads it, and an image deleted on the forge afterwards is still there.

:func:`queue_copies` runs after the delivery's transaction committed, in its
own transaction: it renders the description as the issue page would, takes
the images the policy sends to a copy, and records each through the same
path as the copy route (``external_image_copies.request_copy``), within the
same caps of waiting URLs (``room_for_new_url``). The beat dispatcher hands
them to the worker. A failure here is logged and never touches the issue.
"""

from __future__ import annotations

import html
import logging
import re

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.error_text import describe_error
from specivo.services.external_image_copies import request_copy, room_for_new_url
from specivo.services.external_image_keys import copy_key
from specivo.services.external_images import ExternalImagesMode, read_policy, reset_policy, use_policy

logger = logging.getLogger(__name__)

#: At most this many images of one issue are recorded.
MAX_IMAGES_PER_ISSUE = 20

_COPY_ATTR = re.compile(r'data-external-copy="([^"]*)"')


def copy_urls(description: str | None) -> list[str]:
    """The image URLs of *description* the current policy loads from a copy, each once, in order."""
    if not description:
        return []
    from specivo.services.markdown_service import render_plain_markdown

    markup = str(render_plain_markdown(description))
    urls = [html.unescape(url) for url in _COPY_ATTR.findall(markup)]
    return list(dict.fromkeys(urls))[:MAX_IMAGES_PER_ISSUE]


async def queue_copies(session: AsyncSession, description: str | None, *, integration_id: int) -> int:
    """Record the copies of the description's images (module docstring) and commit; returns how many are new."""
    try:
        policy = await read_policy(session)
        if policy.mode is not ExternalImagesMode.COPY:
            return 0
        token = use_policy(policy)
        try:
            urls = copy_urls(description)
        finally:
            reset_policy(token)
        requester = f"issue_mirror:{integration_id}"
        recorded = 0
        for url in urls:
            if not await room_for_new_url(session, requester, url):
                break
            recorded += int(await request_copy(session, copy_key(url), url, requester))
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - the issue is committed; a copy can still be asked for on reading
        logger.warning("Could not record the image copies of a mirrored issue (%s)", describe_error(exc))
        await session.rollback()
        return 0
    return recorded
