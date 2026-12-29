"""The project sidebar's module-gated entries, worked out once per full page load.

``load_project_navigation_for_path`` runs from ``get_current_user_optional``,
which every signed-in page goes through: on a full page load (a ``GET`` that
is not an htmx request) of a route whose path names a project key
(``/projects/{key}/…``, ``/projects/{project_key}/…`` and the board lane pages
under ``/partials/projects/{project_key}/…``) it resolves the key and asks
``specivo.services.project_navigation`` what the sidebar may link. A page
whose project is not in its path (the issue pages, ``/issue/{issue_ref}/…``)
calls :func:`load_project_navigation` once it has the project.

The context processor :func:`project_navigation_context` hands the answer to
every template as ``project_navigation``; the sidebar uses it only on the
pages of the project it is about. Resolving the key here costs the page
nothing: ``ProjectService.get_by_key`` keeps the answer for the page's own
lookup (``project_key_cache``), and the permission answers come from the
session's caches the page reads anyway.

Nothing here decides access to the page: a reader who may not reach the
project gets the page's own 404, and the answer, computed for a project the
reader holds no role in, links nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.core.api_audit import route_template
from specivo.core.exceptions import NotFoundError
from specivo.services.project_navigation import ProjectNavigation, project_navigation
from specivo.services.project_service import ProjectService
from specivo.web.deps import renders_full_page

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

#: Where :func:`load_project_navigation` leaves the answer (a ``ProjectNavigation``).
PROJECT_NAVIGATION_STATE_KEY = "project_navigation"

#: The route prefixes whose pages render a project's sidebar from a key in the path.
_PROJECT_ROUTE_PREFIXES = ("/projects/{", "/partials/projects/{")
#: The path parameters that name the project's key on those routes.
_KEY_PARAMS = ("project_key", "key")

_projects = ProjectService()


def _path_key(request: Request) -> str | None:
    """The project key the matched route's path names, or None for a route about no project."""
    # The template without the stealth prefix, whichever way FastAPI keeps included routers' paths.
    template = route_template(request.scope)
    if template is None or not template.startswith(_PROJECT_ROUTE_PREFIXES):
        return None
    for name in _KEY_PARAMS:
        value = request.path_params.get(name)
        if isinstance(value, str) and value:
            return value
    return None


async def load_project_navigation(request: Request, db: AsyncSession, user: User, project: Project) -> None:
    """Work out *project*'s sidebar entries for *user*, once per full page load and project."""
    if renders_full_page(request):
        await load_navigation_for_answer(request, db, user, project)


async def load_navigation_for_answer(request: Request, db: AsyncSession, user: User, project: Project) -> None:
    """:func:`load_project_navigation` for a request that is no page load but answers with a page: a refused form."""
    known = getattr(request.state, PROJECT_NAVIGATION_STATE_KEY, None)
    if isinstance(known, ProjectNavigation) and known.project_id == project.id:
        return
    setattr(request.state, PROJECT_NAVIGATION_STATE_KEY, await project_navigation(db, user, project))


async def load_project_navigation_for_path(request: Request, db: AsyncSession, user: User) -> None:
    """:func:`load_project_navigation` for the project the route's path names, if it names one."""
    if not renders_full_page(request):
        return
    key = _path_key(request)
    if key is None:
        return
    try:
        project = await _projects.get_by_key(db, key)
    except NotFoundError:
        return  # the page answers 404 itself
    await load_project_navigation(request, db, user, project)


def project_navigation_context(request: Request) -> dict[str, object]:
    """Template context processor: ``project_navigation`` for the sidebar (None when not loaded).

    Named apart from any page variable on purpose: a context processor's keys
    override the page's own context.
    """
    return {"project_navigation": getattr(request.state, PROJECT_NAVIGATION_STATE_KEY, None)}
