"""The Content-Security-Policy header, and the middleware that fits it to the external images policy.

CSP: 'unsafe-eval' required by Alpine.js (standard build) for inline
x-data/x-on/x-bind expressions.  The CSP build was evaluated but is too
restrictive for real-world templates (no :class objects, no inline
ternaries, no property negation).  'unsafe-inline' needed for
style-src (inline style= attributes) and script-src (inline handlers
in a few legacy templates).

connect-src is spelled out although default-src covers it: fetch, the
live-updates WebSocket (``{prefix}/ws/``, same origin) and nothing else.
CSP Level 3 makes 'self' match ws: and wss: on the page's own host and
port; Chromium, Firefox and WebKit (Safari 16 and later) follow it. Older
Safari refuses the socket, and the realtime client then polls instead.

media-src is spelled out for the same reason: meeting recordings play in
<audio>/<video> from the meeting media stream route, same origin only.

img-src is ``'self' data:`` plus exactly the sites the administrator allows
images from (``specivo.services.external_images``); by default none, so a
page never makes the reader's browser contact another site for an image.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from starlette.types import ASGIApp, Message, Receive, Scope, Send

if TYPE_CHECKING:
    from specivo.services.external_images import ExternalImagesPolicy

logger = logging.getLogger(__name__)

_CSP_HEADER = b"content-security-policy"


def content_security_policy(image_sources: Sequence[str] = ()) -> bytes:
    """The CSP header value, with *image_sources* (validated ``scheme://host[:port]`` entries) added to img-src."""
    img_src = " ".join(["'self'", "data:", *image_sources])
    return (
        "default-src 'self'; script-src 'self' 'unsafe-eval' 'unsafe-inline';"
        " style-src 'self' 'unsafe-inline';"
        f" img-src {img_src}; font-src 'self'; media-src 'self'; connect-src 'self'; frame-ancestors 'none'"
    ).encode("ascii")


class ExternalImagesPolicyMiddleware:
    """Take one snapshot of the external images policy per HTTP request.

    Markdown rendered while handling the request follows the snapshot, and the
    response's CSP header lists the same sites, so a page and its header
    always agree. A response that sets its own CSP (an attachment download's
    sandbox) keeps it. If the policy cannot be read, the request runs with
    images from other sites blocked.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from specivo.services import external_images

        policy = await _load_policy()
        header = content_security_policy(policy.csp_sources())

        async def send_with_csp(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(name.lower() == _CSP_HEADER for name, _value in headers):
                    headers.append((_CSP_HEADER, header))
                    message["headers"] = headers
            await send(message)

        token = external_images.use_policy(policy)
        try:
            await self.app(scope, receive, send_with_csp)
        finally:
            external_images.reset_policy(token)


async def _load_policy() -> ExternalImagesPolicy:
    from specivo.core.database import get_session_factory
    from specivo.services import external_images

    policy = external_images.fresh_cached_policy()
    if policy is not None:
        return policy
    try:
        async with get_session_factory()() as session:
            return await external_images.cached_policy(session)
    except Exception:  # a broken read must not break every page: block, as by default
        logger.warning("Could not read the external images policy; blocking images from other sites", exc_info=True)
        # Not on every request while the database is away: try again after a short while.
        external_images.keep_policy(external_images.BLOCKED, external_images.RETRY_SECONDS)
        return external_images.BLOCKED
