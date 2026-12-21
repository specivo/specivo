"""Resolve project filters through the same reach rules as project reads."""

from __future__ import annotations

from collections.abc import Iterable
from itertools import islice

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, PermissionDeniedError, UnauthorizedError
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.project_service import ProjectService

MAX_SEARCH_PROJECTS = 50
MAX_SEARCH_PROJECT_KEY_LENGTH = 128

_projects = ProjectService()


def split_keys(values: Iterable[str], *, limit: int = MAX_SEARCH_PROJECTS) -> list[str]:
    """Read up to *limit* keys from repeated or comma-separated query parameters."""
    keys = (key for value in values for part in value.split(",") if (key := part.strip()))
    return list(islice(keys, limit))


async def resolve(
    session: AsyncSession, user: User, keys: Iterable[str], *, skip_missing: bool = False
) -> list[Project]:
    """Return unique reachable projects in input order, including lookups by retired keys.

    Every inaccessible key is handled like a missing one. Guests always get
    the same refusal for either case, even when other keys are readable.
    """
    projects: dict[int, Project] = {}
    seen: set[str] = set()
    for key in keys:
        canonical = key.upper()
        if canonical in seen:
            continue
        seen.add(canonical)
        try:
            project = await _projects.get_readable_by_key(session, key, user)
        except AnonymousAccessDeniedError:
            raise
        except NotFoundError, PermissionDeniedError, UnauthorizedError:
            # Echo the key as typed: the stored key of a renamed or hidden project must not leak.
            if skip_missing:
                continue
            raise NotFoundError(f"Project '{key}' not found") from None
        projects[project.id] = project
    return list(projects.values())
