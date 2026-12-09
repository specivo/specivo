"""The glossary beside concept extraction: a found alias attaches to the curated concept, a run never
drops a curated or archived concept, new extracted concepts get their primary term, and a merge keeps
the reviewed mention of a source.

Extraction runs with a fake model (``concept_helpers.FakeModel``): no HTTP call is ever made.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.schemas.glossary import GlossaryConceptCreate
from specivo.services import acting_principal, glossary_merge
from specivo.services.concept_extraction import ENABLED_SETTING, extract_project
from specivo.services.glossary_service import GlossaryFilters, GlossaryService
from tests.integration.concept_helpers import FakeModel, _no_queued_extraction, concept, enable
from tests.integration.link_graph_helpers import World, build_world, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

assert _no_queued_extraction  # the autouse fixture, imported to be active here

_glossary = GlossaryService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "GLS")


async def _curate(db: AsyncSession, world: World, name: str, aliases: list[str]) -> EntityConcept:
    with acting_principal.signed_in(world.admin.id):
        created = await _glossary.create(db, world.home, GlossaryConceptCreate(name=name, aliases=aliases), world.admin)
    await db.commit()
    return created


async def _concepts(db: AsyncSession, world: World) -> dict[str, EntityConcept]:
    rows = await db.execute(select(EntityConcept).where(EntityConcept.project_id == world.home.id))
    return {c.normalized: c for c in rows.scalars()}


async def _mentions(db: AsyncSession, concept_id: int) -> list[ConceptMention]:
    rows = await db.execute(select(ConceptMention).where(ConceptMention.concept_id == concept_id))
    return list(rows.scalars())


async def test_a_found_alias_attaches_its_mention_to_the_curated_concept(db_session, world):
    await enable(db_session, world.home, world.admin)
    sso = await _curate(db_session, world, "Single sign-on", ["SSO", "OIDC login"])
    bug = await issue(db_session, world, world.home, "Login fails", "The SSO page times out.")

    await extract_project(
        db_session, world.home.id, client=FakeModel(answers={"Login fails": [concept("sso", "SSO", "feature")]})
    )

    concepts = await _concepts(db_session, world)
    assert set(concepts) == {"single sign-on"}
    mentions = await _mentions(db_session, sso.id)
    assert [(m.source_issue_id, m.origin) for m in mentions] == [(bug.id, "llm")]


async def test_a_name_and_its_alias_in_one_source_store_one_mention(db_session, world):
    await enable(db_session, world.home, world.admin)
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    await issue(db_session, world, world.home, "Login", "Single sign-on, also called SSO.")

    result = await extract_project(
        db_session,
        world.home.id,
        client=FakeModel(
            answers={
                "Login": [
                    concept("Single sign-on", "Single sign-on", "feature", 0.7),
                    concept("SSO", "SSO", "feature", 0.9),
                ]
            }
        ),
    )

    assert result.mentions == 1
    assert [m.confidence for m in await _mentions(db_session, sso.id)] == [0.9]


async def test_a_run_drops_orphans_but_never_a_curated_or_archived_concept(db_session, world):
    await enable(db_session, world.home, world.admin)
    await _curate(db_session, world, "Audit log", [])
    item = await issue(db_session, world, world.home, "Ledger", "The ledger and the release train.")
    await extract_project(
        db_session,
        world.home.id,
        client=FakeModel(answers={"Ledger": [concept("Ledger", "ledger"), concept("Release train", "release train")]}),
    )
    concepts = await _concepts(db_session, world)
    assert set(concepts) == {"audit log", "ledger", "release train"}
    # Every concept has exactly one primary term, the extracted ones too.
    primaries = await db_session.execute(
        select(ConceptTerm.concept_id, ConceptTerm.normalized).where(ConceptTerm.is_primary.is_(True))
    )
    assert {n for cid, n in primaries if cid in {c.id for c in concepts.values()}} == set(concepts)
    concepts["release train"].archived_at = utcnow()
    await db_session.commit()

    item.description = "Nothing to see now."
    await db_session.commit()
    await extract_project(db_session, world.home.id, client=FakeModel())

    assert set(await _concepts(db_session, world)) == {"audit log", "release train"}
    assert await db_session.scalar(select(ConceptTerm.id).where(ConceptTerm.normalized == "ledger")) is None


async def test_curated_concepts_stay_listed_when_extraction_is_off(db_session, world):
    await _curate(db_session, world, "Audit log", ["Audit trail"])
    db_session.add(EntityConcept(project_id=world.home.id, name="Ledger", normalized="ledger", kind="feature"))
    await db_session.commit()
    assert not (world.home.settings or {}).get(ENABLED_SETTING)

    rows, total = await _glossary.page(db_session, world.reader, world.home, GlossaryFilters())
    assert [c.name for c in rows] == ["Audit log"] and total == 1


async def test_a_merge_keeps_the_reviewed_mention_over_a_surer_one(db_session, world):
    await enable(db_session, world.home, world.admin)
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    login = await _curate(db_session, world, "Login portal", [])
    item = await issue(db_session, world, world.home, "Portal", "The login portal.")
    confirmed = ConceptMention(
        concept_id=sso.id,
        source_issue_id=item.id,
        passage="login",
        span_start=4,
        span_end=9,
        confidence=0.65,
        origin="llm",
        confirmed_at=utcnow(),
        confirmed_by_id=world.admin.id,
    )
    surer = ConceptMention(
        concept_id=login.id,
        source_issue_id=item.id,
        passage="login portal",
        span_start=4,
        span_end=16,
        confidence=0.99,
        origin="llm",
    )
    db_session.add_all([confirmed, surer])
    await db_session.commit()
    confirmed_id = confirmed.id

    with acting_principal.signed_in(world.admin.id):
        await glossary_merge.merge(db_session, world.home, login, sso, world.admin)
    await db_session.commit()

    kept = await _mentions(db_session, sso.id)
    assert [m.id for m in kept] == [confirmed_id]
    terms = (
        await db_session.execute(
            select(ConceptTerm.term, ConceptTerm.is_primary).where(ConceptTerm.concept_id == sso.id)
        )
    ).all()
    assert sorted(terms) == [("Login portal", False), ("SSO", False), ("Single sign-on", True)]


async def test_a_confirmed_mention_outranks_a_rejected_one_and_a_rejection_outranks_a_guess():
    from types import SimpleNamespace

    from specivo.services.glossary_mentions import mention_rank

    def mention(mid: int, *, confirmed: bool = False, rejected: bool = False, confidence: float = 0.5):
        return SimpleNamespace(
            id=mid,
            confirmed_at=utcnow() if confirmed else None,
            rejected_at=utcnow() if rejected else None,
            origin="llm",
            confidence=confidence,
        )

    confirmed, rejected, guess = (
        mention(1, confirmed=True, confidence=0.1),
        mention(2, rejected=True),
        mention(3, confidence=0.99),
    )
    assert max([rejected, confirmed, guess], key=mention_rank) is confirmed
    assert max([guess, rejected], key=mention_rank) is rejected
