"""Glossary matching over REST: the dry-run count per reader, and reviewing a rule's mention.

Requests are made by non-admins with their own API keys or sign-ins. No AI provider is configured.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention
from specivo.models.wiki import WikiContent
from specivo.schemas.glossary import GlossaryConceptCreate
from specivo.services import acting_principal, glossary_match_count
from specivo.services.glossary_rematch import rematch_project
from specivo.services.glossary_service import GlossaryService
from tests.integration.glossary_world import World, base, build_glossary_world, call
from tests.integration.link_graph_helpers import issue
from tests.integration.link_review_helpers import Cast, add_permissions, build_cast, stored, use_browser

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_glossary_world(db_session, "GMA")
    w.issues["open"].description = "Turn on SSO for staff, and `sso` in code."
    w.issues["secret"].description = "The vendor wants (SSO) too."
    assert w.page is not None
    db_session.add(
        WikiContent(
            page_id=w.page.id, author_id=w.user("manager").id, text="Plan the single sign-on rollout.", version=2
        )
    )
    await db_session.commit()
    return w


async def _count(client: AsyncClient, world: World, who: str, **params: object):
    return await call(client, world, who, "GET", f"{base(world)}match-count/", params=params)


async def test_the_dry_run_counts_only_what_the_caller_may_see(client: AsyncClient, world: World):
    expected = {
        "manager": (2, 0),  # both issues; "SSO" is not in the page
        "recorder": (1, 0),  # the private issue is not counted
    }
    for who, (issues, pages) in expected.items():
        resp = await _count(client, world, who, term="sso")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["issues"], body["wiki_pages"], body["count"]) == (issues, pages, issues + pages), who
        assert body["term"] == "sso" and body["match_case"] is False and body["capped"] is False

    phrase = (await _count(client, world, "recorder", term="Single  Sign-On")).json()
    assert (phrase["issues"], phrase["wiki_pages"]) == (0, 1)
    assert (await _count(client, world, "manager", term="SSO", match_case=True)).json()["count"] == 2
    assert (await _count(client, world, "manager", term="Sso", match_case=True)).json()["count"] == 0
    # The lower-case "sso" is only in a code span.
    assert (await _count(client, world, "manager", term="sso", match_case=True)).json()["count"] == 0


async def test_the_dry_run_needs_manage_glossary_and_hides_the_project(client: AsyncClient, world: World):
    for who in ("reader", "wiki_reader"):
        assert (await _count(client, world, who, term="sso")).status_code == 403, who
    bad = await _count(client, world, "manager", term="Q")
    assert bad.status_code == 422 and bad.json()["errors"][0]["code"] == "glossary_invalid_term"
    assert (await _count(client, world, "outsider", term="sso")).status_code == 404
    assert (await _count(client, world, None, term="sso")).status_code == 401


async def test_the_dry_run_folds_case_as_the_matcher_does_and_stops_at_its_cap(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    world.issues["open"].description = "Ship to the Straße office."
    await db_session.commit()
    # Python folds "ß" to "ss"; PostgreSQL's lower() does not, so no SQL prefilter may drop the row.
    assert (await _count(client, world, "manager", term="STRASSE")).json()["issues"] == 1
    assert (await _count(client, world, "manager", term="straße")).json()["issues"] == 1

    monkeypatch.setattr(glossary_match_count, "MAX_ROWS_SCANNED", 1)
    capped = (await _count(client, world, "manager", term="sso")).json()
    assert capped["capped"] is True and capped["issues"] == 1  # one row read, and it matched


# ---------------------------------------------------------------------------
# Reviewing a rule's mention
# ---------------------------------------------------------------------------


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "GMR")


async def test_rejecting_a_rule_mention_needs_manage_glossary_and_it_stays_rejected(client, db_session, cast):
    db, world = db_session, cast.world
    with acting_principal.signed_in(world.admin.id):
        sso = await GlossaryService().create(
            db, world.home, GlossaryConceptCreate(name="Single sign-on", aliases=["SSO"]), world.admin
        )
    await db.commit()
    bug = await issue(db, world, world.home, "SSO login fails")
    await rematch_project(db, world.home.id)
    row = next(r for r in await _mentions(db) if r.concept_id == sso.id)

    await use_browser(client, cast.alex)  # edit_issues, but not manage_glossary
    refused = await client.post("/api/v1/links/reject/", json={"edge": f"mention:{row.id}"})
    assert refused.status_code == 403

    await add_permissions(db, cast.alex, world.home, ["manage_glossary"])
    resp = await client.post("/api/v1/links/reject/", json={"edge": f"mention:{row.id}"})
    assert resp.status_code == 200, resp.text
    assert (await stored(db, ConceptMention, row.id)).rejected_at is not None

    await rematch_project(db, world.home.id)
    after = await stored(db, ConceptMention, row.id)
    assert after.rejected_at is not None and after.source_issue_id == bug.id


async def _mentions(db: AsyncSession) -> list[ConceptMention]:
    from sqlalchemy import select

    return list((await db.execute(select(ConceptMention).order_by(ConceptMention.id))).scalars())
