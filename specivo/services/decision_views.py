"""Decisions as one reader may see them (``DecisionOut``), for a whole page in a fixed number of queries.

What is shown: the decision's own fields to every reader of the project; its
deciders, and who recorded it and for whom (``link_provenance``: the same
shape and the same ``shows_people`` rule as the links of the graph, so an
anonymous reader is told no names); its source and the targets of its links
only when the reader may open them (``decision_items``); the numbers it
supersedes and the one that superseded it (same project).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, true

from specivo.models.decision import Decision, DecisionDecider, DecisionLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.decision import DeciderOut, DecisionLinkOut, DecisionOut, SourceOut
from specivo.services import link_provenance
from specivo.services.decision_items import ItemsView, load_view, target_of
from specivo.services.entity_link_people import shows_people
from specivo.services.entity_link_types import decision_ref
from specivo.services.permission_service import visible_users_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def deciders_of(session: AsyncSession, reader: User, decision_ids: Sequence[int]) -> dict[int, list[DeciderOut]]:
    """The deciders of each decision, in order, as *reader* may see them.

    A user *reader* may see (``visible_users_clause``, the user directory's
    rule) comes with login and display name; one they may not see is shown as
    ``hidden`` with neither, the same for every hidden user. A free-text name
    is shown as written. The caller gives an anonymous reader no deciders at
    all (``shows_people``).
    """
    if not decision_ids:
        return {}
    clause = await visible_users_clause(session, reader)
    seen = clause if clause is not None else true()
    rows = await session.execute(
        select(DecisionDecider.decision_id, DecisionDecider.name, User.login, User.display_name, seen)
        .outerjoin(User, User.id == DecisionDecider.user_id)
        .where(DecisionDecider.decision_id.in_(decision_ids))
        .order_by(DecisionDecider.decision_id, DecisionDecider.position, DecisionDecider.id)
    )
    out: dict[int, list[DeciderOut]] = defaultdict(list)
    for decision_id, name, login, display_name, visible in rows:
        if login is not None and not visible:
            out[decision_id].append(DeciderOut(hidden=True))
        else:
            out[decision_id].append(DeciderOut(login=login, display_name=display_name, name=name))
    return out


async def links_of(session: AsyncSession, decision_ids: Sequence[int]) -> dict[int, list[DecisionLink]]:
    """The stored links of each decision, oldest first."""
    if not decision_ids:
        return {}
    rows = (
        await session.execute(
            select(DecisionLink)
            .where(DecisionLink.decision_id.in_(decision_ids))
            .order_by(DecisionLink.decision_id, DecisionLink.id)
        )
    ).scalars()
    out: dict[int, list[DecisionLink]] = defaultdict(list)
    for link in rows:
        out[link.decision_id].append(link)
    return out


async def _supersession(
    session: AsyncSession, decisions: Sequence[Decision]
) -> tuple[dict[int, list[int]], dict[int, int]]:
    """``(supersedes, superseded_by)``: by decision id, the numbers it superseded, and the number that superseded it."""
    ids = [d.id for d in decisions]
    later_ids = {d.superseded_by_id for d in decisions if d.superseded_by_id is not None}
    supersedes: dict[int, list[int]] = defaultdict(list)
    for by_id, number in await session.execute(
        select(Decision.superseded_by_id, Decision.number)
        .where(Decision.superseded_by_id.in_(ids))
        .order_by(Decision.number)
    ):
        if by_id is not None:
            supersedes[by_id].append(number)
    numbers: dict[int, int] = {}
    if later_ids:
        rows = await session.execute(select(Decision.id, Decision.number).where(Decision.id.in_(later_ids)))
        numbers = {decision_id: number for decision_id, number in rows}
    superseded_by = {d.id: numbers[d.superseded_by_id] for d in decisions if d.superseded_by_id in numbers}
    return supersedes, superseded_by


def _link_out(link: DecisionLink, view: ItemsView, shape: dict[str, Any]) -> DecisionLinkOut | None:
    node = view.target(link)
    if node is None:
        return None
    return DecisionLinkOut(
        id=link.id,
        link_type=link.link_type,
        target=node.ref,
        target_type=target_of(link)[0],
        title=node.title,
        status=node.status,
        url=node.url,
        at=link.created_at,
        provenance=shape,
    )


def _recorder(shape: dict[str, Any]) -> dict[str, Any]:
    """The ``recorded_by`` / ``agent`` / ``on_behalf_of`` / ``autonomous`` / ``recorded`` fields of a shape."""
    return {
        "recorded_by": shape.get("by"),
        "agent": shape.get("agent"),
        "on_behalf_of": shape.get("on_behalf_of"),
        "autonomous": bool(shape.get("autonomous")),
        "recorded": link_provenance.recorded_label(shape),
    }


async def decisions_out(session: AsyncSession, reader: User, decisions: Sequence[Decision]) -> list[DecisionOut]:
    """``DecisionOut`` of each of *decisions* (any projects) for *reader*, in their order; see the module docstring.

    The caller has checked that *reader* may read the decisions themselves.
    """
    if not decisions:
        return []
    ids = [d.id for d in decisions]
    project_keys: dict[int, str] = {
        project_id: key
        for project_id, key in await session.execute(
            select(Project.id, Project.key).where(Project.id.in_({d.project_id for d in decisions}))
        )
    }
    people = shows_people(reader)
    deciders = await deciders_of(session, reader, ids) if people else {}
    links = await links_of(session, ids)
    all_links = [link for rows in links.values() for link in rows]
    view = await load_view(session, reader, decisions, all_links)
    supersedes, superseded_by = await _supersession(session, decisions)
    shapes = await link_provenance.shapes_for(session, reader, [*decisions, *all_links])
    decision_shapes = dict(zip(ids, shapes[: len(decisions)], strict=True))
    link_shapes = dict(zip([link.id for link in all_links], shapes[len(decisions) :], strict=True))
    parts = _Parts(view, deciders, links, link_shapes, supersedes, superseded_by)
    return [
        _decision_out(decision, project_keys[decision.project_id], decision_shapes[decision.id], parts)
        for decision in decisions
    ]


@dataclass(frozen=True, slots=True)
class _Parts:
    """What ``decisions_out`` loaded for a batch, by decision id (links by link id)."""

    view: ItemsView
    deciders: dict[int, list[DeciderOut]]
    links: dict[int, list[DecisionLink]]
    link_shapes: dict[int, dict[str, Any]]
    supersedes: dict[int, list[int]]
    superseded_by: dict[int, int]


def _decision_out(decision: Decision, key: str, shape: dict[str, Any], parts: _Parts) -> DecisionOut:
    source = parts.view.source(decision)
    shown = [_link_out(link, parts.view, parts.link_shapes[link.id]) for link in parts.links.get(decision.id, [])]
    return DecisionOut(
        ref=decision_ref(key, decision.number),
        project_key=key,
        number=decision.number,
        title=decision.title,
        statement=decision.statement,
        rationale=decision.rationale,
        status=decision.status,
        decided_on=decision.decided_on,
        needs_implementation=decision.needs_implementation,
        deciders=parts.deciders.get(decision.id, []),
        source=SourceOut(**source) if source is not None else None,
        supersedes=parts.supersedes.get(decision.id, []),
        superseded_by=parts.superseded_by.get(decision.id),
        links=[link for link in shown if link is not None],
        provenance=shape,
        lock_version=decision.lock_version,
        created_at=decision.created_at,
        updated_at=decision.updated_at,
        **_recorder(shape),
    )


async def visible_source_nodes(session: AsyncSession, reader: User, decisions: Sequence[Decision]) -> ItemsView:
    """The items view of *decisions* (their sources and links) for *reader*; for callers that filter by item."""
    links = await links_of(session, [d.id for d in decisions])
    return await load_view(session, reader, decisions, [link for rows in links.values() for link in rows])
