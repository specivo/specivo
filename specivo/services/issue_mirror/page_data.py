"""The issue-mirroring data of the Repositories tab, next to ``repositories_data``.

- ``issue_mirror_providers``: the providers whose issues can be mirrored;
- ``issue_mirror_people``: ``{user id: {display_name, login, avatar_url}}``
  for every id in any repository's ``notify_user_ids`` and ``assignee_id``,
  and every person a rule assigns,
  in the shape of the shared user autocomplete, so the form shows the
  people already chosen without a request each;
- ``issue_mirror_tags``: ``{tag id: {name, color}}`` for the project's tags
  that rules add. Trackers, priorities and statuses are on the page anyway.

The tab requires ``manage_project``; the people listed are the ones a
manager of the project already put in its settings, and only those the
viewer may list (``visible_users_clause``): an id the viewer cannot see
stays out, and the form shows it as unknown.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.repository import RepositoryIntegration
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.services.issue_mirror.mapping import ASSIGNEE, TAG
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
        ids.extend(rule.target_id for rule in block.rules if rule.target == ASSIGNEE)
    return list(dict.fromkeys(ids))


async def page_data(session: AsyncSession, integrations: list[RepositoryIntegration], viewer: User) -> dict[str, Any]:
    """``issue_mirror_providers`` and the names the blocks need (module docstring); at most two queries."""
    from specivo.services.user_listing import visible_users_clause

    ids = people_ids(integrations)
    people: dict[str, dict[str, Any]] = {}
    if ids:
        stmt = select(User.id, User.display_name, User.login, User.avatar_url).where(User.id.in_(ids))
        visible = await visible_users_clause(session, viewer)
        if visible is not None:
            stmt = stmt.where(visible)
        rows = await session.execute(stmt)
        people = {
            str(row.id): {"display_name": row.display_name, "login": row.login, "avatar_url": row.avatar_url}
            for row in rows
        }
    return {
        "issue_mirror_providers": list(MIRROR_PROVIDERS),
        "issue_mirror_people": people,
        "issue_mirror_tags": await _tags(session, integrations),
    }


async def _tags(session: AsyncSession, integrations: list[RepositoryIntegration]) -> dict[str, dict[str, Any]]:
    blocks = [block for integration in integrations if (block := mirror_settings(integration)) is not None]
    ids = {rule.target_id for block in blocks for rule in block.rules if rule.target == TAG}
    if not ids:
        return {}
    projects = {integration.project_id for integration in integrations}
    rows = await session.execute(
        select(Tag.id, Tag.name, Tag.color).where(Tag.id.in_(ids), Tag.project_id.in_(projects))
    )
    return {str(row.id): {"name": row.name, "color": row.color} for row in rows}
