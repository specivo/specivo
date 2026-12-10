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
from tests.integration.link_review_helpers import Cast, add_permissions, build_cast, mention, stored, use_browser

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


async def test_with_the_wiki_module_off_manage_glossary_reviews_no_rule_mention(client, db_session, cast):
    from tests.integration.wiki_module_off_helpers import wiki_off, wiki_on

    db, world = db_session, cast.world
    with acting_principal.signed_in(world.admin.id):
        await GlossaryService().create(db, world.home, GlossaryConceptCreate(name="Audit log", aliases=[]), world.admin)
    await db.commit()
    bug = await issue(db, world, world.home, "Audit log is empty")
    await rematch_project(db, world.home.id)
    [row] = await _mentions(db)
    await add_permissions(db, cast.alex, world.home, ["manage_glossary"])
    await use_browser(client, cast.alex)  # edit_issues and manage_glossary
    block_url = f"/partials/issues/{bug.display_key}/mentions/"
    assert 'value="reject"' in (await client.get(block_url)).text

    await wiki_off(db, world.home)
    # The glossary is managed only with the wiki on: no buttons, and the review is refused.
    assert 'value="reject"' not in (await client.get(block_url)).text
    for op in ("reject", "confirm"):
        refused = await client.post(f"/api/v1/links/{op}/", json={"edge": f"mention:{row.id}"})
        assert refused.status_code == 403, op
    after = await stored(db, ConceptMention, row.id)
    assert after.rejected_at is None and after.confirmed_at is None

    await wiki_on(db, world.home)
    assert (await client.post("/api/v1/links/reject/", json={"edge": f"mention:{row.id}"})).status_code == 200


async def test_the_links_block_reads_the_review_rights_once(client, db_session, cast, monkeypatch):
    from specivo.services import link_review

    db, world = db_session, cast.world
    with acting_principal.signed_in(world.admin.id):
        await GlossaryService().create(db, world.home, GlossaryConceptCreate(name="Audit log", aliases=[]), world.admin)
    await db.commit()
    bug = await issue(db, world, world.home, "Audit log is empty")
    quiet = await issue(db, world, world.home, "Nothing named here")
    guessed = await issue(db, world, world.home, "Ledger totals drift")
    await rematch_project(db, world.home.id)
    await mention(db, guessed, "Ledger")
    await use_browser(client, cast.alex)

    edit_reads: list[str] = []
    glossary_reads: list[int] = []
    real_check = link_review.check_permission
    real_holds = link_review._holds

    async def check(user, project_id, permission, session):
        edit_reads.append(str(permission))
        return await real_check(user, project_id, permission, session)

    async def holds(session, user, project_id, permission):
        glossary_reads.append(project_id)
        return await real_holds(session, user, project_id, permission)

    monkeypatch.setattr(link_review, "check_permission", check)
    monkeypatch.setattr(link_review, "_holds", holds)

    assert (await client.get(f"/partials/issues/{bug.display_key}/mentions/")).status_code == 200
    assert len(edit_reads) == 1 and glossary_reads == [world.home.id]
    edit_reads.clear()
    glossary_reads.clear()
    # No mention at all: neither permission is read.
    assert (await client.get(f"/partials/issues/{quiet.display_key}/mentions/")).status_code == 200
    assert edit_reads == [] and glossary_reads == []
    # Only the model's mentions: the edit permission is read, manage_glossary is not.
    assert (await client.get(f"/partials/issues/{guessed.display_key}/mentions/")).status_code == 200
    assert len(edit_reads) == 1 and glossary_reads == []


async def test_a_mention_that_becomes_a_rules_while_it_is_reviewed_needs_manage_glossary(
    client, db_session, cast, monkeypatch
):
    from sqlalchemy import update

    from specivo.models.provenance import ORIGIN_RULE
    from specivo.services import link_review

    db, world = db_session, cast.world
    bug = await issue(db, world, world.home, "Ledger totals drift")
    row = await mention(db, bug, "Ledger")
    real_find = link_review._FINDERS["mention"]

    async def find_then_rematch(session, found_row):
        found = await real_find(session, found_row)
        # A glossary rematch takes the row over between the unlocked read and the locked one.
        await session.execute(update(ConceptMention).where(ConceptMention.id == row.id).values(origin=ORIGIN_RULE))
        return found

    monkeypatch.setitem(link_review._FINDERS, "mention", find_then_rematch)
    await use_browser(client, cast.alex)  # edit_issues, but not manage_glossary
    refused = await client.post("/api/v1/links/reject/", json={"edge": f"mention:{row.id}"})
    assert refused.status_code == 403
    assert (await stored(db, ConceptMention, row.id)).rejected_at is None
