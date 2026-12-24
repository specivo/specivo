"""The htmx body-only answer of a page whose state lives in its URL (the timeline, the calendars).

Such a page renders in full for a plain request and, for an htmx navigation
inside it (``HX-Target`` names the page's body element), the body alone, with
the URL to push (``HX-Push-Url``). A history restore
(``HX-History-Restore-Request``) always gets the whole page. Without htmx, a
URL that names the state in another form (a plain GET form submit) is
redirected (303) to its canonical form, so a reload or a shared link gives
the same address the page's own links do.

Every answer carries :data:`PAGE_HEADERS`: the pages list private titles, so
no shared cache keeps them, and the page and its body differ by the htmx
headers.
"""

from __future__ import annotations

from urllib.parse import parse_qsl

from fastapi import Request
from fastapi.responses import Response

from specivo.core.app_url import prefixed
from specivo.web.deps import redirect_to

#: The headers of every answer of such a page, whole or body only.
PAGE_HEADERS = {"Cache-Control": "private, no-store", "Vary": "HX-Request, HX-Target, HX-History-Restore-Request"}


def is_htmx(request: Request) -> bool:
    """The request was sent by htmx."""
    return request.headers.get("HX-Request") == "true"


def wants_body(request: Request, body_id: str) -> bool:
    """An htmx navigation inside the page (it targets the element *body_id*): answer the body alone."""
    headers = request.headers
    return is_htmx(request) and headers.get("HX-Target") == body_id and not headers.get("HX-History-Restore-Request")


def finish(response: Response, push_url: str | None = None) -> Response:
    """*response* with :data:`PAGE_HEADERS`, and ``HX-Push-Url`` set to *push_url* (an app path) when given."""
    response.headers.update(PAGE_HEADERS)
    if push_url is not None:
        response.headers["HX-Push-Url"] = prefixed(push_url)
    return response


def canonical_redirect(request: Request, pairs: list[tuple[str, str]], url: str) -> Response | None:
    """A 303 to *url* when a plain (non-htmx) request's query is not *pairs*, the state's canonical query.

    None for an htmx request (its answer pushes the canonical URL itself) and for a query that is canonical.
    The caller decides when not to redirect at all, such as when the page must say what was dropped.
    """
    if is_htmx(request):
        return None
    if parse_qsl(request.url.query, keep_blank_values=True) == pairs:
        return None
    return finish(redirect_to(url, status_code=303))
