"""Curated concepts in the link graph, whatever the extraction setting; the SQL threshold; the store's lock.

- A curated concept and its mentions show with the extraction off; an
  archived one never shows; ``concept:KEY/<alias>`` resolves through the
  concept's terms; a glossary rule's mention is read with the extraction off.
- A concept's degree is counted in SQL with the project's threshold, read
  the way ``concept_extraction.confidence_threshold`` reads it.
- Extraction stores a source under the project's glossary lock.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.models.project import Project
from specivo.models.provenance import ORIGIN_LLM, ORIGIN_RULE
from specivo.services.concept_extraction import (
    ENABLED_SETTING,
    THRESHOLD_SETTING,
    ExtractedConcept,
    confidence_threshold,
)
from specivo.services.concept_store import drop_orphan_concepts, store_source
from specivo.services.entity_link_concepts import resolve_concept, threshold_clause
from specivo.services.entity_link_service import resolve_root
from specivo.services.provenance import stamp
from tests.integration.link_graph_helpers import World, build_world, issue, links

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: The advisory lock class of a project's glossary (``concept_store``).
GLOSSARY_LOCK = int(LockNamespace.GLOSSARY)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "GLG")


async def _extraction(db: AsyncSession, project: Project, on: bool) -> None:
    project.settings = {**(project.settings or {}), ENABLED_SETTING: on}
    await db.commit()


async def _concept(
    db: AsyncSession, project: Project, name: str, aliases: tuple[str, ...] = (), *, curated: bool = True
) -> EntityConcept:
    concept = EntityConcept(
        project_id=project.id,
        name=name,
        normalized=name.lower(),
        kind="feature",
        curated_at=utcnow() if curated else None,
    )
    db.add(concept)
    await db.flush()
    for term in (name, *aliases):
        db.add(
            ConceptTerm(
                concept_id=concept.id,
                project_id=project.id,
                term=term,
                normalized=term.lower(),
                is_primary=term == name,
            )
        )
    await db.commit()
    return concept


async def _mention(
    db: AsyncSession, concept: EntityConcept, source_issue_id: int, *, origin: str = ORIGIN_LLM, confidence: float = 0.9
) -> ConceptMention:
    row = ConceptMention(
        concept_id=concept.id,
        source_issue_id=source_issue_id,
        passage=concept.name,
        span_start=0,
        span_end=len(concept.name),
        confidence=confidence,
        origin=origin,
    )
    db.add(row)
    await db.commit()
    return row


# ---------------------------------------------------------------------------
# Visibility with the extraction off
# ---------------------------------------------------------------------------


async def test_a_curated_concept_shows_with_the_extraction_off_and_an_extracted_one_does_not(db_session, world):
    item = await issue(db_session, world, world.home, "Rollout", "Single sign-on and the Ledger.")
    sso = await _concept(db_session, world.home, "Single sign-on")
    ledger = await _concept(db_session, world.home, "Ledger", curated=False)
    await _mention(db_session, sso, item.id)
    await _mention(db_session, ledger, item.id)
    await _extraction(db_session, world.home, False)
    key = world.home.key

    graph = await links.get_links(db_session, world.reader, ("issue", item.id), kinds=["mentions"])
    assert [(n.ref, n.degree) for n in graph.nodes] == [(f"concept:{key}/single sign-on", 1)]
    root = await resolve_root(db_session, world.reader, f"concept:{key}/single sign-on", hubs=True)
    members = await links.get_links(db_session, world.reader, root)
    assert [n.ref for n in members.nodes] == [item.display_key]
    with pytest.raises(NotFoundError):
        await resolve_root(db_session, world.admin, f"concept:{key}/ledger", hubs=True)


async def test_an_archived_concept_is_never_shown(db_session, world):
    item = await issue(db_session, world, world.home, "Rollout", "Single sign-on.")
    sso = await _concept(db_session, world.home, "Single sign-on")
    await _mention(db_session, sso, item.id)
    await _mention(db_session, await _concept(db_session, world.home, "Audit log"), item.id, origin=ORIGIN_RULE)
    sso.archived_at = utcnow()
    await db_session.commit()
    key = world.home.key

    for on in (False, True):
        await _extraction(db_session, world.home, on)
        with pytest.raises(NotFoundError):
            await resolve_root(db_session, world.admin, f"concept:{key}/single sign-on", hubs=True)
        graph = await links.get_links(db_session, world.admin, ("issue", item.id), kinds=["mentions"])
        assert [n.ref for n in graph.nodes] == [f"concept:{key}/audit log"]


async def test_an_alias_resolves_the_concept_through_its_terms(db_session, world):
    item = await issue(db_session, world, world.home, "Rollout", "SSO first.")
    sso = await _concept(db_session, world.home, "Single sign-on", ("SSO", "OIDC login"))
    await _mention(db_session, sso, item.id)
    await _extraction(db_session, world.home, False)

    for name in ("SSO", "oidc login", "Single sign-on"):
        root = await resolve_root(db_session, world.reader, f"concept:{world.home.key}/{name}", hubs=True)
        assert root == ("concept", sso.id)
    with pytest.raises(NotFoundError):
        await resolve_root(db_session, world.reader, f"concept:{world.home.key}/sign-on", hubs=True)


async def test_a_concept_without_a_term_is_not_resolved_by_its_name(db_session, world):
    """Only the terms resolve a name: the old fallback on the concept's own key is gone."""
    orphan = EntityConcept(project_id=world.home.id, name="Ghost", normalized="ghost", kind="term")
    db_session.add(orphan)
    await db_session.commit()
    assert await resolve_concept(db_session, world.home, "Ghost") is None


async def test_a_rule_mention_is_read_with_the_extraction_off(db_session, world):
    item = await issue(db_session, world, world.home, "Rollout", "The audit log and the Ledger.")
    audit = await _concept(db_session, world.home, "Audit log")
    await _mention(db_session, audit, item.id, origin=ORIGIN_RULE, confidence=1.0)
    await _extraction(db_session, world.home, False)

    graph = await links.get_links(db_session, world.reader, ("issue", item.id), kinds=["mentions"])
    assert [(e.target, (e.provenance or {}).get("origin")) for e in graph.edges] == [
        (f"concept:{world.home.key}/audit log", ORIGIN_RULE)
    ]
    assert graph.nodes[0].degree == 1


# ---------------------------------------------------------------------------
# Degrees in SQL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["0.8", "0.05", "1.5", "1e400", '"0.9"', '"abc"', '{"a": 1}', "true", "null", None],
    ids=["number", "below min", "above max", "huge", "string", "text", "object", "bool", "null", "missing"],
)
async def test_the_sql_threshold_reads_the_setting_as_python_does(db_session, world, raw):
    settings = {k: v for k, v in (world.home.settings or {}).items() if k != THRESHOLD_SETTING}
    world.home.settings = settings
    await db_session.commit()
    if raw is not None:
        await db_session.execute(
            text("UPDATE projects SET settings = jsonb_set(settings, ARRAY[:key], CAST(:raw AS jsonb)) WHERE id = :id"),
            {"key": THRESHOLD_SETTING, "raw": raw, "id": world.home.id},
        )
        await db_session.commit()
    in_sql = await db_session.scalar(select(threshold_clause()).where(Project.id == world.home.id))
    stored = await db_session.scalar(select(Project.settings).where(Project.id == world.home.id))
    assert in_sql == pytest.approx(confidence_threshold(stored))


async def test_a_degree_counts_only_mentions_at_or_above_the_projects_threshold(db_session, world):
    first = await issue(db_session, world, world.home, "One", "Ledger.")
    second = await issue(db_session, world, world.home, "Two", "Ledger.")
    ledger = await _concept(db_session, world.home, "Ledger")
    await _mention(db_session, ledger, first.id, confidence=0.7)
    await _mention(db_session, ledger, second.id, confidence=0.5)
    root = ("issue", first.id)

    async def degree() -> int:
        graph = await links.get_links(db_session, world.admin, root, kinds=["mentions"], suggestions=True)
        return graph.nodes[0].degree

    assert await degree() == 1  # the default 0.6
    world.home.settings = {**(world.home.settings or {}), THRESHOLD_SETTING: 0.5}
    await db_session.commit()
    assert await degree() == 2
    world.home.settings = {**world.home.settings, THRESHOLD_SETTING: 0.8}
    await db_session.commit()
    assert await degree() == 0


# ---------------------------------------------------------------------------
# The glossary lock
# ---------------------------------------------------------------------------


async def _holds_glossary_lock(db: AsyncSession, project_id: int) -> bool:
    count = await db.scalar(
        select(func.count())
        .select_from(text("pg_locks"))
        .where(
            text("locktype = 'advisory' AND classid = :cls AND objid = :obj AND objsubid = 2 AND granted"),
            text("pid = pg_backend_pid()"),
        )
        .params(cls=GLOSSARY_LOCK, obj=project_id)
    )
    return bool(count)


async def test_the_extraction_store_step_takes_the_project_glossary_lock(db_session, world):
    # The test's outer transaction never ends, so a lock taken here stays until the test is over.
    item = await issue(db_session, world, world.home, "Rollout", "Single sign-on.")
    await _extraction(db_session, world.home, True)
    assert not await _holds_glossary_lock(db_session, world.home.id)

    found = [ExtractedConcept("Single sign-on", "single sign-on", "feature", "Single sign-on", 0, 14, 0.9)]
    stored = await store_source(
        db_session, world.home.id, ("issue", item.id), "hash", found, stamp(None, ORIGIN_LLM, "model")
    )
    assert stored == 1
    assert await _holds_glossary_lock(db_session, world.home.id)
    assert not await _holds_glossary_lock(db_session, world.hidden.id)


async def test_dropping_orphan_concepts_takes_the_project_glossary_lock(db_session, world):
    assert not await _holds_glossary_lock(db_session, world.home.id)
    await drop_orphan_concepts(db_session, world.home.id)
    assert await _holds_glossary_lock(db_session, world.home.id)
