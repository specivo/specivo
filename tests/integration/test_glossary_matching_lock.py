"""Rule matching takes the project's glossary lock, as extraction and merge do, before it reads the terms.

A merge takes the lock first and then deletes the merged concept; a match that
read the terms before the merge committed would insert a mention of a concept
that is gone (a foreign key error). Holding the same lock, the match waits for
the merge and reads the terms after it. Each test checks the lock is not held
before the step and is held after it (the test's transaction never ends, so a
lock taken in it stays until the test is over).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.lock_namespaces import LockNamespace
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.provenance import ORIGIN_RULE
from specivo.services import glossary_rematch
from specivo.services.glossary_matching import RULE_GLOSSARY, MatchSummary, match_items, match_sources, purge_inactive
from specivo.services.glossary_passages import match_meeting
from specivo.services.glossary_rematch import rematch_project
from tests.integration import link_graph_helpers as graph
from tests.integration import meeting_outcomes_world as outcomes

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _holds_glossary_lock(db: AsyncSession, project_id: int) -> bool:
    count = await db.scalar(
        select(func.count())
        .select_from(text("pg_locks"))
        .where(
            text("locktype = 'advisory' AND classid = :cls AND objid = :obj AND objsubid = 2 AND granted"),
            text("pid = pg_backend_pid()"),
        )
        .params(cls=int(LockNamespace.GLOSSARY), obj=project_id)
    )
    return bool(count)


async def _curated(db: AsyncSession, project: Project, name: str) -> EntityConcept:
    concept = EntityConcept(
        project_id=project.id, name=name, normalized=name.lower(), kind="feature", curated_at=utcnow()
    )
    db.add(concept)
    await db.flush()
    db.add(
        ConceptTerm(concept_id=concept.id, project_id=project.id, term=name, normalized=name.lower(), is_primary=True)
    )
    await db.flush()
    return concept


async def _no_meetings(_session, _project_id):
    return MatchSummary()


@pytest.fixture
async def world(db_session: AsyncSession) -> graph.World:
    return await graph.build_world(db_session, "GML")


async def test_matching_sources_takes_the_project_glossary_lock(db_session, world):
    await _curated(db_session, world.home, "Ledger")
    item = await graph.issue(db_session, world, world.home, "Ledger review")
    assert not await _holds_glossary_lock(db_session, world.home.id)

    summary = await match_sources(db_session, world.home.id, [("issue", item.id)])

    assert summary.inserted == 1
    assert await _holds_glossary_lock(db_session, world.home.id)
    assert not await _holds_glossary_lock(db_session, world.hidden.id)


async def test_matching_items_locks_their_project_and_the_project_whose_concept_mentions_them(db_session, world):
    # A rule mention by a concept of another project (the item moved): forgetting it needs that project's lock too.
    stray = await _curated(db_session, world.hidden, "Tally")
    item = await graph.issue(db_session, world, world.home, "Tally sheet")
    db_session.add(
        ConceptMention(
            concept_id=stray.id,
            source_issue_id=item.id,
            passage="Tally",
            span_start=0,
            span_end=5,
            confidence=1.0,
            origin=ORIGIN_RULE,
            origin_detail=RULE_GLOSSARY,
        )
    )
    await db_session.flush()
    assert not await _holds_glossary_lock(db_session, world.home.id)
    assert not await _holds_glossary_lock(db_session, world.hidden.id)

    summary = await match_items(db_session, [("issue", item.id)])

    assert summary.deleted == 1
    assert await _holds_glossary_lock(db_session, world.home.id)
    assert await _holds_glossary_lock(db_session, world.hidden.id)


async def test_purging_inactive_concepts_takes_the_project_glossary_lock(db_session, world):
    assert not await _holds_glossary_lock(db_session, world.home.id)
    await purge_inactive(db_session, world.home.id)
    assert await _holds_glossary_lock(db_session, world.home.id)


async def test_each_rematch_batch_takes_the_project_glossary_lock(db_session, world, monkeypatch):
    # The purge takes the lock too: leave it out, so only the batch can have taken it.
    async def no_purge(_session, _project_id):
        return 0

    monkeypatch.setattr(glossary_rematch, "purge_inactive", no_purge)
    monkeypatch.setattr(glossary_rematch, "match_project_meetings", _no_meetings)
    await _curated(db_session, world.home, "Ledger")
    await graph.issue(db_session, world, world.home, "Ledger review")
    assert not await _holds_glossary_lock(db_session, world.home.id)

    summary = await rematch_project(db_session, world.home.id)

    assert summary.inserted == 1
    assert await _holds_glossary_lock(db_session, world.home.id)


async def test_matching_a_meeting_takes_its_project_glossary_lock(client: AsyncClient, db_session: AsyncSession):
    world = await outcomes.build_outcomes_world(db_session, "GMM")
    number = await outcomes.meeting(client, world, restricted=False)
    row = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert row is not None
    held_before = await _holds_glossary_lock(db_session, world.project.id)

    await match_meeting(db_session, row)

    assert await _holds_glossary_lock(db_session, world.project.id)
    assert not held_before, "the import must not have taken the lock already, or this test proves nothing"
