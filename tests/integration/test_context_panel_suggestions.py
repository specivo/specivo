"""The Context panel at AI level 1: the Suggested group, and Accept and Dismiss wired to the suggestion endpoint.

A default mock model and hand-made vectors (``link_suggestion_helpers``) give
the root issue one suggested page; no model is ever called. The reader is
Priya-like: a non-admin member of the home project, given the permissions a
test needs (an admin would pass every check).
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import context_pack
from specivo.services import link_suggestion_service as svc
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page
from tests.integration.link_review_helpers import use_browser
from tests.integration.link_suggestion_helpers import _no_queued_tasks, default_model, embed, fill
from tests.integration.test_context_panel_web import rows_by_section

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

assert _no_queued_tasks  # the autouse fixture, imported to be active here

A = [1.0, 0.0, 0.0, 0.0]
NEAR_A = [0.95, 0.31, 0.0, 0.0]


@pytest.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    async def _no_model_call(*_args, **_kwargs):
        raise AssertionError("the context panel never calls an embedding model")

    monkeypatch.setattr("specivo.services.embedding_service.EmbeddingService.generate_embedding", _no_model_call)
    built = await build_world(db_session, "CPV")
    await grant(db_session, built.admin, built.home, ["*"])
    return built


async def _suggested(db: AsyncSession, world: World):
    model = await default_model(db, "cpv-mock")
    await fill(db, world, model, world.home)
    root = await issue(db, world, world.home, "Payment retries", "Retry failed payments.")
    spec = await page(db, world, world.home, "Retry policy", "Backoff doubles each time.")
    await embed(db, model, root, A)
    await embed(db, model, spec, NEAR_A)
    await svc.refresh_vectors(db, model.id, project_id=world.home.id)
    await svc.compute_for_project(db, world.home.id)
    return root, spec


def _url(world: World, ref: str) -> str:
    return f"/partials/projects/{world.home.key}/context/?ref={ref}"


async def test_the_suggested_group_comes_last_and_only_who_may_link_gets_the_buttons(client, db_session, world):
    root, _spec = await _suggested(db_session, world)
    spec_ref = f"wiki:{world.home.key}/retry-policy"

    await use_browser(client, world.reader)  # may view, may not edit issues
    text = (await client.get(_url(world, root.display_key))).text
    rows = rows_by_section(text)
    assert list(rows)[-1] == "suggested" and rows["suggested"] == [spec_ref]
    assert "similar content" in text and 'value="accept"' not in text

    rest = (await client.get("/api/v1/context-pack/", params={"ref": root.display_key})).json()
    assert [i["ref"] for i in next(s for s in rest["sections"] if s["name"] == "suggested")["items"]] == [spec_ref]


async def test_accepting_from_the_panel_turns_the_suggestion_into_a_linked_row(client, db_session, world, monkeypatch):
    from tests.integration.link_suggestion_helpers import add_permission

    root, _spec = await _suggested(db_session, world)
    spec_ref = f"wiki:{world.home.key}/retry-policy"
    await add_permission(db_session, world.reader, world.home, "edit_issues")
    await use_browser(client, world.reader)

    resolve = context_pack.resolve_pack_root
    roots = []

    async def record_root(session, user, ref):
        roots.append(ref)
        return await resolve(session, user, ref)

    monkeypatch.setattr(context_pack, "resolve_pack_root", record_root)
    text = (await client.get(_url(world, root.display_key))).text
    assert roots == [root.display_key]
    assert 'hx-trigger="sp-refresh-context from:body"' in text
    assert 'value="accept"' in text and 'name="view" value="context"' in text
    assert 'hx-target="closest .sp-context-panel"' in text

    resp = await client.post(
        "/partials/link-suggestions/",
        data={
            "ref": root.display_key,
            "other_ref": spec_ref,
            "op": "accept",
            "link_type": "documents",
            "view": "context",
            "budget": "4000",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["HX-Trigger-After-Swap"] == "sp-refresh-suggestions"
    assert 'data-testid="context-panel"' in resp.text and "Linked." in resp.text
    rows = rows_by_section(resp.text)
    assert rows["specs"] == [spec_ref]
    assert "suggested" not in rows
    # Accepting "documents" from the issue stores "this issue documents the page".
    assert "documented by this issue" in resp.text


async def test_dismissing_from_the_panel_keeps_the_panel_and_a_refusal_shows_in_it(client, db_session, world):
    root, _spec = await _suggested(db_session, world)
    spec_ref = f"wiki:{world.home.key}/retry-policy"
    await use_browser(client, world.reader)  # no edit_issues: refused, shown in the panel
    resp = await client.post(
        "/partials/link-suggestions/",
        data={"ref": root.display_key, "other_ref": spec_ref, "op": "dismiss", "view": "context"},
    )
    assert resp.status_code == 200, resp.text
    assert "HX-Trigger-After-Swap" not in resp.headers
    assert 'data-testid="context-panel"' in resp.text and 'role="alert"' in resp.text
    assert rows_by_section(resp.text)["suggested"] == [spec_ref]


async def test_dismissing_from_possibly_related_refreshes_the_context_panel(client, db_session, world):
    from tests.integration.link_suggestion_helpers import add_permission

    root, spec = await _suggested(db_session, world)
    spec_ref = f"wiki:{world.home.key}/{spec.slug}"
    await add_permission(db_session, world.reader, world.home, "edit_issues")
    await use_browser(client, world.reader)
    related = await client.get(f"/partials/issues/{root.display_key}/suggestions/")
    assert 'hx-trigger="sp-refresh-suggestions from:body"' in related.text
    assert spec_ref in related.text

    resp = await client.post(
        "/partials/link-suggestions/", data={"ref": root.display_key, "other_ref": spec_ref, "op": "dismiss"}
    )

    assert resp.status_code == 200 and resp.headers["HX-Trigger-After-Swap"] == "sp-refresh-context"
    fresh = await client.get(_url(world, root.display_key))
    assert "suggested" not in rows_by_section(fresh.text)
