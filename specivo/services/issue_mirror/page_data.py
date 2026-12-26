"""The issue-mirroring data of the Repositories tab, next to ``repositories_data``.

- ``issue_mirror_providers``: the providers whose issues can be mirrored;
- ``issue_mirror_people``: ``{user id: {display_name, login, avatar_url}}``
  for every id in any repository's ``notify_user_ids`` and ``assignee_id``,
  in the shape of the shared user autocomplete, so the form shows the
  people already chosen without a request each.

The tab requires ``manage_project``; the people listed are the ones a
manager of the project already put in its settings.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.repository import RepositoryIntegration
from specivo.models.user import User
from specivo.services.issue_mirror.settings import MIRROR_PROVIDERS, mirror_settings


def people_ids(integrations: Iterable[RepositoryIntegration]) -> list[int]:
    """Every person named in the integrations' blocks, each once, in order."""
    ids: list[int] = []
    for integration in integrations:
        block = mirror_settings(integration)
        if block is None:
            continue
        ids.extend(block.notify_user_ids)
        if block.assignee_id is not None:
            ids.append(block.assignee_id)
    return list(dict.fromkeys(ids))


async def page_data(session: AsyncSession, integrations: list[RepositoryIntegration]) -> dict[str, Any]:
    """``issue_mirror_providers`` and ``issue_mirror_people`` (module docstring); one query at most."""
    ids = people_ids(integrations)
    people: dict[str, dict[str, Any]] = {}
    if ids:
        rows = await session.execute(
            select(User.id, User.display_name, User.login, User.avatar_url).where(User.id.in_(ids))
        )
        people = {
            str(row.id): {"display_name": row.display_name, "login": row.login, "avatar_url": row.avatar_url}
            for row in rows
        }
    return {"issue_mirror_providers": list(MIRROR_PROVIDERS), "issue_mirror_people": people}
