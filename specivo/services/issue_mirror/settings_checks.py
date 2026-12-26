"""Who among the notify list may be shown the private issues the mirror creates.

One function, so the rule has one place: :func:`can_see_private`. A
separate change adds the project permission to see other people's private
issues; this function is where that permission will be read. Until then it
returns every id it is given, so saving a private block refuses nobody for
privacy (the project-wide visibility check still applies).
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project


async def can_see_private(session: AsyncSession, project: Project, user_ids: Sequence[int]) -> set[int]:  # noqa: ARG001 - read by the coming permission
    """The ids among *user_ids* who may see private issues of *project* that someone else wrote."""
    return set(user_ids)
