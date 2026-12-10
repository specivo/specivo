"""The Links block ("Mentioned in", "Linked from"): where each link came from, and Confirm / Reject on concepts.

Every row carries its provenance label; the concepts the item mentions are
listed with theirs, and whoever may edit the item gets Confirm and Reject on
the ones a model made. A button posts to ``/partials/links/review/`` and the
block comes back updated, without a page reload. A project with no AI at all
still renders labels for its text links.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention
from tests.integration.link_graph_helpers import comment, issue, rebuild
from tests.integration.link_review_helpers import Cast, build_cast, mention, stored, use_browser

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "LRW")


async def _block(client, ref: str) -> str:
    resp = await client.get(f"/partials/issues/{ref}/mentions/")
    assert resp.status_code == 200, resp.text
    return resp.text


async def test_labels_for_on_behalf_autonomous_and_unknown(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    await mention(db, root, "Ledger", on_behalf_of=cast.priya)
    await mention(db, root, "Billing", autonomous=True)
    await mention(db, root, "Invoices")
    await use_browser(client, cast.alex)

    html = await _block(client, root.display_key)
    assert 'data-testid="link-concepts"' in html
    assert f"LLM, started by {cast.priya.login}, not confirmed" in html
    assert "LLM (autonomous), not confirmed" in html
    assert "LLM, not confirmed" in html  # nobody recorded: no "started by"
    assert html.count('value="confirm"') == 3 and html.count('value="reject"') == 3


async def test_confirm_updates_the_block_and_a_reader_gets_no_buttons(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")

    await use_browser(client, cast.priya)
    html = await _block(client, root.display_key)
    assert "LLM, not confirmed" in html and 'value="confirm"' not in html

    await use_browser(client, cast.alex)
    resp = await client.post(
        "/partials/links/review/", data={"ref": root.display_key, "edge": f"mention:{row.id}", "op": "confirm"}
    )
    assert resp.status_code == 200, resp.text
    assert "Confirmed." in resp.text
    assert f"LLM, accepted by {cast.alex.login}" in resp.text
    assert 'value="confirm"' not in resp.text and 'value="reject"' in resp.text
    saved = await stored(db, ConceptMention, row.id)
    assert saved.confirmed_by_id == cast.alex.id and saved.confirmed_via_api_key_id is None

    resp = await client.post(
        "/partials/links/review/", data={"ref": root.display_key, "edge": f"mention:{row.id}", "op": "reject"}
    )
    assert resp.status_code == 200
    assert "Rejected." in resp.text and "Ledger" not in resp.text.split("Rejected.")[1]
    assert (await stored(db, ConceptMention, row.id)).rejected_at is not None


async def test_a_refusal_is_shown_in_the_block(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    await use_browser(client, cast.priya)
    resp = await client.post(
        "/partials/links/review/", data={"ref": root.display_key, "edge": f"mention:{row.id}", "op": "confirm"}
    )
    assert resp.status_code == 200
    assert "You do not have permission to confirm or reject this link." in resp.text
    assert (await stored(db, ConceptMention, row.id)).confirmed_at is None


async def test_a_project_without_ai_shows_labels_for_text_links(client, db_session, cast):
    db, world = db_session, cast.world
    world.home.settings = {}
    await db.commit()
    root = await issue(db, world, world.home, "Root")
    other = await issue(db, world, world.home, "Other", f"Needs {root.display_key}")
    note = await comment(db, world, other, f"Also {root.display_key}")
    await rebuild(db, other, note)
    await use_browser(client, cast.alex)

    html = await _block(client, root.display_key)
    assert html.count("written in the text") == 2
    assert "link-concepts" not in html and "sp-suggestions-error" not in html
