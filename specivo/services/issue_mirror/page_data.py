"""The issue-mirroring data of the Repositories tab, next to ``repositories_data``.

- ``issue_mirror_providers``: the providers whose issues can be mirrored;
- ``issue_mirror_people``: ``{user id: {display_name, login, avatar_url}}``
  for every id in any repository's ``notify_user_ids`` and ``assignee_id``,
  and every person a rule assigns,
  in the shape of the shared user autocomplete, so the form shows the
  people already chosen without a request each;
- ``issue_mirror_tags``: ``{tag id: {name, color}}`` for the project's tags
  that rules add. Trackers, priorities and statuses are on the page anyway;
- ``issue_mirror_workflow``: what the workflow lets ``$git`` change on
  mirrored issues (:func:`workflow_data`), so the form can say which rules
  it would refuse;
- ``issue_mirror_default_priority_id``: the priority without a rule,
  None while no priority is active.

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

from specivo.models.lookups import Tracker
from specivo.models.repository import RepositoryIntegration
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.models.workflow import WorkflowTransition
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
    """``issue_mirror_providers`` and what the blocks' form needs (module docstring)."""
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
        **await _rules_data(session, integrations),
    }


async def _rules_data(session: AsyncSession, integrations: list[RepositoryIntegration]) -> dict[str, Any]:
    """What only the form of the rules needs; no query while no connected repository can be mirrored."""
    from specivo.services.issue_priorities import find_default_priority_id

    project_id = next((i.project_id for i in integrations if i.provider in MIRROR_PROVIDERS), None)
    if project_id is None:
        return {"issue_mirror_workflow": None, "issue_mirror_default_priority_id": None}
    return {
        "issue_mirror_workflow": await workflow_data(session, project_id),
        "issue_mirror_default_priority_id": await find_default_priority_id(session),
    }


async def workflow_data(session: AsyncSession, project_id: int) -> dict[str, dict[str, Any]] | None:
    """Per tracker its default status (``start``) and the status changes ``$git`` may make (``moves``, [from, to]).

    None while the instance has no workflow rules: everything is allowed then.
    """
    from specivo.services.repository_git_membership import mirror_role_ids

    if await session.scalar(select(WorkflowTransition.id).limit(1)) is None:
        return None
    role_ids = await mirror_role_ids(session, project_id)
    trackers = await session.execute(select(Tracker.id, Tracker.default_status_id))
    data: dict[str, dict[str, Any]] = {str(row.id): {"start": row.default_status_id, "moves": []} for row in trackers}
    moves = await session.execute(
        select(WorkflowTransition.tracker_id, WorkflowTransition.old_status_id, WorkflowTransition.new_status_id)
        .where(WorkflowTransition.role_id.in_(role_ids))
        .distinct()
    )
    for move in moves:
        data[str(move.tracker_id)]["moves"].append([move.old_status_id, move.new_status_id])
    return data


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
