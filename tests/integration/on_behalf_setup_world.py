"""Shared set-up of the "on behalf of" tests for a project's setup and wiki page tags.

Built on ``on_behalf_writes_world``. In ``home``, ``alex`` and the service
accounts ``for_alex``, ``for_priya``, ``for_dana`` and ``loner`` also hold
``manage_versions``, ``manage_sprints`` and ``manage_project``. So every
agent may make the writes by its own rights, and only its person decides:
``priya`` cannot reach ``home``, ``dana`` reads only; ``alex`` may.

``home`` holds a version ``v1``, a tag ``kept`` (on the issue ``seed`` and
on the wiki page ``notes``), an issue metadata schema ``Fields``, an active
sprint ``Now`` holding ``seed`` (open) and a planned sprint ``Next``.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.metadata_schema import MetadataSchema
from specivo.models.sprint import Sprint
from specivo.models.tag import Tag, TagLink
from specivo.models.version import Version
from specivo.schemas.metadata_schema import MetadataSchemaCreate
from specivo.schemas.sprint import SprintCreate
from specivo.schemas.version import VersionCreate
from specivo.services.metadata_schema_service import MetadataSchemaService
from specivo.services.sprint_service import SprintService
from specivo.services.tag_service import TagService
from specivo.services.version_service import VersionService
from tests.integration.on_behalf_writes_world import World, build_world, grant

#: The setup permissions every agent (and ``alex``) holds in ``home``.
SETUP = ["manage_versions", "manage_sprints", "manage_project"]
#: Agents whose person may not change ``home``'s setup: no access, a reader.
BARRED = ("for_priya", "for_dana")
#: Agents that keep working: one for a member, one for nobody.
ALLOWED = ("for_alex", "loner")

SCHEMA = {"type": "object", "properties": {"size": {"type": "string"}}}


@dataclass
class Setup:
    """The world and the ids of ``home``'s setup rows (plain values survive a rollback)."""

    w: World
    version_id: int
    tag_id: int
    schema_id: int
    active_sprint_id: int
    planned_sprint_id: int


async def build_setup_world(db: AsyncSession, prefix: str) -> Setup:
    """The world of the module docstring; *prefix* keeps keys and logins unique per module."""
    w = await build_world(db, prefix)
    for who in ("alex", "for_alex", "for_priya", "for_dana", "loner"):
        await grant(db, w, who, "home", SETUP)
    version = await VersionService().create(db, w.home, VersionCreate(name="v1"))
    tags = TagService()
    tag, _ = await tags.add_to_wiki_page(db, w.home, w.page_id, "kept", w.user("alex"))
    await tags.add_to_issue(db, w.home, w.seed_id, "kept", w.user("alex"))
    schema = await MetadataSchemaService().create(
        db, w.home.id, MetadataSchemaCreate(name="Fields", schema_definition=SCHEMA)
    )
    sprints = SprintService()
    active = await sprints.create(db, w.home, SprintCreate(name="Now"))
    planned = await sprints.create(db, w.home, SprintCreate(name="Next"))
    seed = await db.get(Issue, w.seed_id)
    assert seed is not None
    seed.sprint_id = active.id
    await db.flush()
    await sprints.start_sprint(db, active, w.user("alex"))
    await db.commit()
    return Setup(w, version.id, tag.id, schema.id, active.id, planned.id)


async def _fresh[T](db: AsyncSession, model: type[T], row_id: int) -> T | None:
    stmt = select(model).where(model.id == row_id).execution_options(populate_existing=True)  # type: ignore[attr-defined]
    return await db.scalar(stmt)


async def stored_version(db: AsyncSession, version_id: int) -> Version | None:
    return await _fresh(db, Version, version_id)


async def stored_sprint(db: AsyncSession, sprint_id: int) -> Sprint | None:
    return await _fresh(db, Sprint, sprint_id)


async def stored_tag(db: AsyncSession, tag_id: int) -> Tag | None:
    return await _fresh(db, Tag, tag_id)


async def stored_schema(db: AsyncSession, schema_id: int) -> MetadataSchema | None:
    return await _fresh(db, MetadataSchema, schema_id)


async def issue_sprint(db: AsyncSession, issue_id: int) -> int | None:
    stmt = select(Issue.sprint_id).where(Issue.id == issue_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def counts(db: AsyncSession, s: Setup) -> dict[str, int]:
    """How many versions, sprints, tags and metadata schemas ``home`` holds."""
    home = s.w.home.id
    result: dict[str, int] = {}
    for name, model in (("versions", Version), ("sprints", Sprint), ("tags", Tag), ("schemas", MetadataSchema)):
        stmt = select(func.count(model.id)).where(model.project_id == home)
        result[name] = int(await db.scalar(stmt) or 0)
    return result


async def page_tag_names(db: AsyncSession, page_id: int) -> list[str]:
    stmt = select(Tag.name).join(TagLink, TagLink.tag_id == Tag.id).where(TagLink.wiki_page_id == page_id)
    return sorted(await db.scalars(stmt.execution_options(populate_existing=True)))
