"""Typed links in the Links block of an issue and a wiki page: the list both ways, "Add link", Remove.

The form posts to ``/partials/links/typed/`` and the block comes back; each
change is read back from the other item's block. A reader gets neither the
form nor Remove buttons; a refusal is shown in the block. The target field's
suggestions (``/partials/links/targets/``) list only what the reader may see.
"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.typed_link_service import add_typed_link
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.sql_recorder import recorded_statements
from specivo.web.partials.typed_links import typed_rows
from tests.integration.link_graph_helpers import grant, issue, page
from tests.integration.link_review_helpers import READING, Cast, build_cast, use_browser

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "TLW")


async def _issue_block(client, key: str) -> str:
    resp = await client.get(f"/partials/issues/{key}/mentions/")
    assert resp.status_code == 200, resp.text
    return resp.text


async def _page_block(client, project_key: str, slug: str) -> str:
    resp = await client.get(f"/partials/projects/{project_key}/wiki/{slug}/backlinks/")
    assert resp.status_code == 200, resp.text
    return resp.text


async def test_add_from_a_page_shows_on_the_issue_and_remove_from_the_issue(client, db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Payment spec")
    target = await issue(db, world, world.home, "Card payments")
    page_ref = f"wiki:{world.home.key}/{spec.slug}"
    await use_browser(client, cast.alex)

    html = await _page_block(client, world.home.key, spec.slug)
    assert 'data-testid="typed-link-form"' in html
    assert "documents: describes the target" in html

    resp = await client.post(
        "/partials/links/typed/",
        data={"ref": page_ref, "op": "add", "other_ref": target.display_key, "link_type": "documents"},
    )
    assert resp.status_code == 200, resp.text
    assert "Linked." in resp.text
    assert target.display_key in resp.text

    html = await _issue_block(client, target.display_key)
    assert 'data-testid="typed-link-row"' in html
    assert spec.slug in html and "Payment spec" in html
    (row,) = (await db.execute(select(EntityLink).where(EntityLink.kind == KIND_TYPED_LINK))).scalars().all()
    assert f'value="link:{row.id}"' in html

    resp = await client.post(
        "/partials/links/typed/", data={"ref": target.display_key, "op": "remove", "edge": f"link:{row.id}"}
    )
    assert resp.status_code == 200
    assert "Link removed." in resp.text
    assert 'data-testid="typed-link-row"' not in await _page_block(client, world.home.key, spec.slug)
    events = (
        (
            await db.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type.in_(["typed_link_added", "typed_link_removed"])
                )
            )
        )
        .scalars()
        .all()
    )
    assert sorted(row.event_type for row in events) == ["typed_link_added", "typed_link_removed"]
    assert {row.details["source"] for row in events} == {"web"}


async def test_a_reader_gets_no_form_and_a_refusal_shows_in_the_block(client, db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Ops handbook")
    target = await issue(db, world, world.home, "Pager rota")
    await use_browser(client, cast.alex)
    await client.post(
        "/partials/links/typed/",
        data={
            "ref": f"wiki:{world.home.key}/{spec.slug}",
            "op": "add",
            "other_ref": target.display_key,
            "link_type": "see_also",
        },
    )

    await use_browser(client, cast.priya)
    html = await _issue_block(client, target.display_key)
    assert 'data-testid="typed-link-row"' in html
    assert 'data-testid="typed-link-form"' not in html and 'data-testid="typed-link-remove"' not in html
    resp = await client.post(
        "/partials/links/typed/",
        data={
            "ref": target.display_key,
            "op": "add",
            "other_ref": f"wiki:{world.home.key}/{spec.slug}",
            "link_type": "implements",
        },
    )
    assert resp.status_code == 200
    assert "You do not have permission to link from this item." in resp.text
    # The link Alex made is still listed in the block that came back.
    assert 'data-testid="typed-link-row"' in resp.text


async def test_target_suggestions_list_pages_and_issues_the_reader_may_see(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Lantern root")
    spec = await page(db, world, world.home, "Lantern design")
    other = await issue(db, world, world.home, "Lantern follow-up")
    secret = await issue(db, world, world.home, "Lantern private", private=True)
    elsewhere = await issue(db, world, world.hidden, "Lantern elsewhere")
    await use_browser(client, cast.priya)
    resp = await client.get("/partials/links/targets/", params={"ref": root.display_key, "q": "Lantern"})
    assert resp.status_code == 200, resp.text
    keys = [row["key"] for row in resp.json()]
    assert keys[0] == f"wiki:{world.home.key}/{spec.slug}"
    assert other.display_key in keys
    assert root.display_key not in keys
    assert secret.display_key not in keys and elsewhere.display_key not in keys
    assert "Lantern private" not in resp.text and "Lantern elsewhere" not in resp.text


async def test_remove_follows_each_source_project(client, db_session, cast):
    """Remove is shown on an incoming link only where the reader may edit its source, project by project."""
    db, world = db_session, cast.world
    await grant(db, cast.alex, world.hidden, READING)
    target = await issue(db, world, world.home, "Refund flow")
    own = await page(db, world, world.home, "Refund spec")
    foreign = await page(db, world, world.hidden, "Refund audit")
    rows = {}
    for source in (own, foreign):
        found = await add_typed_link(db, world.admin, ("wiki_page", source.id), ("issue", target.id), "documents")
        rows[source.id] = found.edge
    await db.commit()

    await use_browser(client, cast.alex)
    html = await _issue_block(client, target.display_key)

    def row(edge: str) -> str:
        match = re.search(rf'<li[^>]*data-edge="{edge}".*?</li>', html, re.DOTALL)
        assert match, edge
        return match.group(0)

    assert 'data-testid="typed-link-remove"' in row(rows[own.id])
    assert 'data-testid="typed-link-remove"' not in row(rows[foreign.id])
    assert 'data-testid="typed-link-form"' in html


async def test_typed_link_reads_batch_project_lookups_for_incoming_links(db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Release checklist")
    root_key = ("issue", root.id)
    query_counts = []
    for count in (1, 6):
        sources = [await page(db, world, world.home, f"Checklist {count}-{n}") for n in range(count)]
        for source in sources:
            await add_typed_link(db, cast.alex, ("wiki_page", source.id), root_key, "documents")
        await db.commit()

        with recorded_statements(db) as statements:
            block = await typed_rows(db, cast.alex, root_key)

        assert len(block["typed"]) == (1 if count == 1 else 7)
        assert all(row["can_remove"] for row in block["typed"])
        project_queries = [sql for sql in statements if "JOIN projects ON projects.id = wikis.project_id" in sql]
        query_counts.append(len(project_queries))
    assert query_counts == [3, 3]
