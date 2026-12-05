"""A rejected or confirmed concept mention survives the next extraction run of the same source.

The run's store step replaces only the mentions nobody decided on: one a
person rejected stays rejected (and out of the reads), one a person confirmed
stays confirmed, and neither comes back as a new unconfirmed row.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention
from specivo.services.concept_extraction import ExtractedConcept, _Source, _store_source
from specivo.services.provenance import Stamp
from tests.integration.link_graph_helpers import issue
from tests.integration.link_review_helpers import Cast, build_cast, mention

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "LRX")


def _found(name: str) -> ExtractedConcept:
    return ExtractedConcept(
        name=name,
        normalized=name.lower(),
        kind="feature",
        passage=name,
        span_start=0,
        span_end=len(name),
        confidence=0.8,
    )


async def test_a_decided_mention_survives_a_new_run(db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    rejected = await mention(db, root, "Ledger")
    confirmed = await mention(db, root, "Billing")
    waiting = await mention(db, root, "Invoices")
    rejected.rejected_at = utcnow()
    confirmed.confirmed_by_id = cast.alex.id
    confirmed.confirmed_at = utcnow()
    await db.commit()

    source = _Source(item=("issue", root.id), text="Ledger Billing Invoices", hash="h2")
    found = [_found("Ledger"), _found("Billing"), _found("Invoices")]
    await _store_source(db, world.home.id, source, found, Stamp(origin="llm", origin_detail="small-model"))
    await db.commit()

    rows = {
        row.passage: row
        for row in (
            await db.execute(
                select(ConceptMention)
                .where(ConceptMention.source_issue_id == root.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    assert set(rows) == {"Ledger", "Billing", "Invoices"}  # one row each, none duplicated
    assert rows["Ledger"].id == rejected.id and rows["Ledger"].rejected_at is not None
    assert rows["Billing"].id == confirmed.id and rows["Billing"].confirmed_at is not None
    assert rows["Invoices"].id != waiting.id and rows["Invoices"].confirmed_at is None  # replaced by the run
