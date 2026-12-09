"""The decision log's world with glossary roles, shared by the glossary tests.

``build_world`` (``decision_world``) under a key prefix unique to the calling
module, plus a Curator role (view issues and wiki, manage glossary) for
``recorder``, ``scoped`` and the three agents. So:

- ``recorder`` curates; ``reader`` (view issues) and ``wiki_reader`` (view
  wiki) are members without ``manage_glossary``; ``outsider`` is no member;
- ``agent_for_recorder`` works for ``recorder``; ``agent_for_reader`` works for
  ``reader``, who may not manage the glossary; ``loner`` works for nobody;
- ``scoped`` curates in both projects, with a key limited to ``<P>B``.

No AI provider is configured anywhere: nothing here can call a model.
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention, EntityConcept
from specivo.models.member import Member, MemberRole
from specivo.models.provenance import ORIGIN_LLM
from specivo.services.permission_service import clear_role_cache
from tests.integration.decision_world import World, build_world, call
from tests.integration.meeting_world import _role

CURATOR = ["view_issues", "view_wiki", "manage_glossary"]
CURATORS = ("recorder", "scoped", "agent_for_recorder", "agent_for_reader", "loner")

__all__ = ["World", "build_glossary_world", "call", "create", "extracted"]


async def build_glossary_world(db: AsyncSession, prefix: str) -> World:
    world = await build_world(db, prefix)
    role = await _role(db, f"{prefix} Curator", CURATOR)
    for project in (world.project, world.other):
        for name in CURATORS:
            if name == "scoped" or project.id == world.project.id:
                member = await db.scalar(
                    select(Member).where(Member.project_id == project.id, Member.user_id == world.user(name).id)
                )
                assert member is not None
                db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return world


def base(world: World) -> str:
    return f"/api/v1/projects/{world.prefix}/glossary/"


async def create(client: AsyncClient, world: World, who: str = "recorder", **fields: object) -> dict:
    """Create a concept through REST as *who*; its JSON."""
    body = {"name": "Single sign-on", "aliases": ["SSO", "OIDC login"], **fields}
    resp = await call(client, world, who, "POST", base(world), json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def extracted(
    db: AsyncSession, world: World, name: str, normalized: str, mentions: dict[str, float], *, kind: str = "feature"
) -> EntityConcept:
    """An extracted concept of the world's project with its primary term and LLM mentions in world issues."""
    from specivo.models.concept import ConceptTerm

    concept = EntityConcept(project_id=world.project.id, name=name, normalized=normalized, kind=kind)
    db.add(concept)
    await db.flush()
    db.add(
        ConceptTerm(
            concept_id=concept.id, project_id=world.project.id, term=name, normalized=normalized, is_primary=True
        )
    )
    for issue_name, confidence in mentions.items():
        db.add(
            ConceptMention(
                concept_id=concept.id,
                source_issue_id=world.issues[issue_name].id,
                passage=name,
                span_start=0,
                span_end=len(name),
                confidence=confidence,
                origin=ORIGIN_LLM,
            )
        )
    await db.commit()
    return concept
