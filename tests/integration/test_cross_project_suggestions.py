"""Cross-project suggestion policy, centred similarity, decisions and read visibility."""

import json
from itertools import product

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.mcp.tools.issues import _show_issue
from specivo.mcp.tools.links import _get_links
from specivo.models.entity_link import EntityLink
from specivo.models.link_suggestion import EntitySuggestion
from specivo.models.relation import IssueRelation
from specivo.services.cross_project_suggestions import SETTING, set_instance_opt_in
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.link_suggestion_decisions import decide
from specivo.services.link_suggestion_service import compute_for_items, compute_for_project
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page
from tests.integration.link_suggestion_helpers import _no_queued_tasks, add_permission, default_model, embed, key
from tests.integration.test_keyword_link_suggestions import BODY, FILLER_TITLES, TITLE

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="function")]
assert _no_queued_tasks

graph = EntityLinkService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "CPS")


@pytest.fixture
async def keyword_pair(db_session, world):
    for project in (world.home, world.hidden):
        project.settings = {"similar_links_method": "keyword"}
        for title in FILLER_TITLES:
            # Distinct text, so only the intentionally matching items cross the threshold.
            await issue(db_session, world, project, title if project == world.home else f"Other {title[::-1]}")
    root = await issue(db_session, world, world.home, TITLE, BODY)
    target = await issue(db_session, world, world.hidden, TITLE, BODY)
    return root, target


@pytest.mark.parametrize(("instance", "home", "hidden"), tuple(product((False, True), repeat=3)))
async def test_bilateral_opt_in(db_session, world, keyword_pair, instance, home, hidden):
    root, target = keyword_pair
    await set_instance_opt_in(db_session, instance, world.admin)
    world.home.settings = {**world.home.settings, SETTING: home}
    world.hidden.settings = {**world.hidden.settings, SETTING: hidden}
    await db_session.flush()
    await compute_for_project(db_session, world.hidden.id)
    await compute_for_project(db_session, world.home.id)
    # A second sweep in reverse order still stores one canonical pair.
    await compute_for_project(db_session, world.hidden.id)
    rows = (
        await db_session.scalars(
            select(EntitySuggestion).where(EntitySuggestion.project_id != EntitySuggestion.target_project_id)
        )
    ).all()
    if instance and home and hidden:
        assert [(r.source, r.target, r.project_id, r.target_project_id, r.method) for r in rows] == [
            (key(root), key(target), world.home.id, world.hidden.id, "keyword")
        ]
    else:
        assert rows == []


async def _enable_pair(db_session, world):
    await set_instance_opt_in(db_session, True, world.admin)
    for project in (world.home, world.hidden):
        project.settings = {**project.settings, SETTING: True}
    await db_session.flush()
    await compute_for_project(db_session, world.hidden.id)
    await compute_for_project(db_session, world.home.id)


async def test_decisions_require_both_permissions_and_opt_out_prunes_only_pending(db_session, world, keyword_pair):
    root, target = keyword_pair
    wiki = await page(db_session, world, world.hidden, TITLE, BODY)
    wiki_to_dismiss = await page(db_session, world, world.hidden, "Invoice export CSV guide", BODY)
    await _enable_pair(db_session, world)
    await grant(db_session, world.reader, world.hidden, ["view_issues", "view_wiki"])
    with pytest.raises(PermissionDeniedError):
        await decide(db_session, world.reader, "accept", key(root), key(target))
    await add_permission(db_session, world.reader, world.home, "manage_issue_relations")
    await add_permission(db_session, world.reader, world.home, "edit_issues")
    for op in ("accept", "dismiss"):
        with pytest.raises(PermissionDeniedError):
            await decide(db_session, world.reader, op, key(root), key(target))
    await add_permission(db_session, world.reader, world.hidden, "manage_issue_relations")
    await add_permission(db_session, world.reader, world.hidden, "manage_wiki")
    await decide(db_session, world.reader, "accept", key(root), key(target))
    await decide(db_session, world.reader, "accept", key(root), key(wiki), link_type="implements")
    await decide(db_session, world.reader, "dismiss", key(root), key(wiki_to_dismiss))
    assert await db_session.scalar(select(IssueRelation.origin_detail)) == "keyword"
    assert (
        await db_session.scalar(select(EntityLink.origin_detail).where(EntityLink.link_type == "implements"))
        == "keyword"
    )

    pending = await issue(db_session, world, world.hidden, "Monthly invoice export CSV", BODY)
    await compute_for_items(db_session, [key(pending)], keyword_only=True)
    assert (await graph.get_links(db_session, world.reader, key(root), kinds=["similar"])).edges
    world.hidden.settings = {**world.hidden.settings, SETTING: False}
    await db_session.flush()
    assert not (await graph.get_links(db_session, world.reader, key(root), kinds=["similar"])).edges
    with pytest.raises(NotFoundError):
        await decide(db_session, world.reader, "dismiss", key(root), key(pending))
    await compute_for_project(db_session, world.hidden.id)
    cross_statuses = (
        await db_session.scalars(
            select(EntitySuggestion.status).where(EntitySuggestion.project_id != EntitySuggestion.target_project_id)
        )
    ).all()
    assert sorted(cross_statuses) == ["accepted", "accepted", "dismissed"]


@pytest.mark.serial
async def test_mcp_hides_unreadable_cross_project_suggestions(db_session, world, keyword_pair):
    from specivo.services.api_key_scope import ProjectScope, bound_scope

    root, target = keyword_pair
    await _enable_pair(db_session, world)
    hidden = await _show_issue(db_session, world.reader, root.display_key)
    assert "Possibly related" not in hidden and target.display_key not in hidden
    data = json.loads(await _get_links(db_session, world.reader, root.display_key, include_suggestions=True))
    assert data["edges"] == []
    await grant(db_session, world.reader, world.hidden, ["view_issues"])
    visible = await _show_issue(db_session, world.reader, root.display_key)
    assert target.display_key in visible and "(keyword)" in visible
    data = json.loads(await _get_links(db_session, world.reader, root.display_key, include_suggestions=True))
    assert [(e["target"], e["method"]) for e in data["edges"]] == [(target.display_key, "keyword")]
    with bound_scope(ProjectScope(frozenset({world.home.id}))):
        scoped = await _show_issue(db_session, world.reader, root.display_key)
        assert "Possibly related" not in scoped and target.display_key not in scoped
        data = json.loads(await _get_links(db_session, world.reader, root.display_key, include_suggestions=True))
        assert not data["edges"]


@pytest.mark.vector_storage
async def test_cross_project_vectors_use_each_projects_mean_and_stricter_threshold(db_session, world):
    model = await default_model(db_session, "cps-mock")
    for project, filler_vector in ((world.home, [0.8, 0.6, 0, 0]), (world.hidden, [0, 0.8, 0.6, 0])):
        project.settings = {"similar_links_method": "embedding", "similar_links_threshold": 0.8}
        for title in FILLER_TITLES:
            filler = await issue(db_session, world, project, title)
            await embed(db_session, model, filler, filler_vector)
    root = await issue(db_session, world, world.home, "Root vector")
    raw_match = await issue(db_session, world, world.hidden, "Raw match")
    centred_match = await issue(db_session, world, world.hidden, "Centred match")
    await embed(db_session, model, root, [0.8, 0, 0.6, 0])
    await embed(db_session, model, raw_match, [0.8, 0, 0.6, 0])
    await embed(db_session, model, centred_match, [-0.25, 0.1, 0.963, 0])
    await _enable_pair(db_session, world)
    found = (
        await db_session.scalars(
            select(EntitySuggestion).where(
                EntitySuggestion.source_issue_id == root.id,
                EntitySuggestion.target_project_id == world.hidden.id,
            )
        )
    ).all()
    assert [(row.target, row.method) for row in found] == [(key(centred_match), "embedding")]
    assert found[0].score < 0.7

    world.hidden.settings = {**world.hidden.settings, "similar_links_threshold": 0.95}
    await db_session.flush()
    await compute_for_project(db_session, world.home.id)
    assert not (await graph.get_links(db_session, world.admin, key(root), kinds=["similar"])).edges


async def test_rest_key_with_one_project_cannot_see_or_decide_the_pair(db_session, client, world, keyword_pair):
    from specivo.services.api_key_service import ApiKeyService

    root, target = keyword_pair
    await _enable_pair(db_session, world)
    await add_permission(db_session, world.reader, world.home, "manage_issue_relations")
    await grant(db_session, world.reader, world.hidden, ["view_issues"])
    headers = {}
    for label, scope in (
        ("both", [world.home.key, world.hidden.key]),
        ("home", [world.home.key]),
    ):
        _, raw_key = await ApiKeyService().create_key(db_session, world.reader.id, label, scopes={"projects": scope})
        headers[label] = {"Authorization": f"Bearer {raw_key}"}
    await db_session.commit()

    url = f"/api/v1/issues/{root.display_key}/links/?kinds=similar"
    visible = await client.get(url, headers=headers["both"])
    assert visible.status_code == 200
    assert [(edge["target"], edge["method"]) for edge in visible.json()["edges"]] == [(target.display_key, "keyword")]
    hidden = await client.get(url, headers=headers["home"])
    assert hidden.status_code == 200
    assert not hidden.json()["edges"] and target.display_key not in hidden.text
    result = await client.post(
        "/api/v1/link-suggestions/dismiss/",
        headers=headers["home"],
        json={"ref": root.display_key, "other_ref": target.display_key},
    )
    assert result.status_code == 404
    assert (await db_session.scalars(select(EntitySuggestion.status))).all().count("dismissed") == 0


async def test_same_project_candidate_survives_older_peer_matches(db_session, world, monkeypatch):
    from specivo.services import keyword_similarity, link_suggestion_service

    monkeypatch.setattr(keyword_similarity, "_CANDIDATES", 2)
    monkeypatch.setattr(link_suggestion_service, "SIMILAR_LINKS_TOP_K", 1)
    await set_instance_opt_in(db_session, True, world.admin)
    for project in (world.hidden, world.home):
        project.settings = {"similar_links_method": "keyword", SETTING: True}
        for title in FILLER_TITLES:
            await issue(db_session, world, project, title if project == world.home else f"Other {title[::-1]}")
    for _ in range(3):
        await issue(db_session, world, world.hidden, TITLE, BODY)
    root = await issue(db_session, world, world.home, TITLE, BODY)
    local = await issue(db_session, world, world.home, f"{TITLE} guide", BODY)
    for project in (world.hidden, world.home):
        await keyword_similarity.refresh_profiles(db_session, project.id)

    await compute_for_items(db_session, [key(root)], keyword_only=True)
    rows = (await db_session.scalars(select(EntitySuggestion))).all()
    assert any((row.source, row.target) == (key(root), key(local)) for row in rows)
    assert any(row.project_id != row.target_project_id for row in rows)


async def test_unrelated_compute_can_run_while_another_project_keeps_its_compute_lock(
    db_session, db_engine, world, monkeypatch
):
    from sqlalchemy import true

    from specivo.core.lock_namespaces import LockNamespace
    from specivo.services import cross_project_suggestions
    from tests.factories.project import ProjectFactory

    # Both connections see the enabled instance setting while their test data is uncommitted.
    monkeypatch.setattr(cross_project_suggestions, "instance_enabled", true)
    world.home.settings = {"similar_links_method": "off"}
    await set_instance_opt_in(db_session, True, world.admin)
    root = await issue(db_session, world, world.home, "Update shipment")
    await compute_for_items(db_session, [key(root)])
    try_lock = text("SELECT pg_try_advisory_xact_lock(:namespace, :project_id)")
    namespace = int(LockNamespace.LINK_SUGGESTIONS)
    async with AsyncSession(db_engine, expire_on_commit=False) as other:
        unrelated = ProjectFactory.build(key="CPSL", settings={"similar_links_method": "off"})
        other.add(unrelated)
        await other.flush()
        assert not await other.scalar(try_lock, {"namespace": namespace, "project_id": world.home.id})
        await other.execute(text("SET LOCAL lock_timeout = '500ms'"))
        assert await compute_for_project(other, unrelated.id) == 0


@pytest.mark.vector_storage
async def test_embedding_neighbours_cap_the_peer_projects(db_session, world, monkeypatch):
    from specivo.models.project import EnabledModule
    from specivo.search import vectors
    from specivo.search.vectors import documents
    from specivo.services.link_suggestion_service import refresh_vectors
    from tests.factories.project import ProjectFactory

    monkeypatch.setattr(documents, "SIMILAR_LINKS_MAX_PEERS", 1)
    extra = ProjectFactory.build(key="CPSP")
    db_session.add(extra)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=extra.id, name="issue_tracking"))
    model = await default_model(db_session, "cps-cap")
    for project in (world.home, world.hidden, extra):
        item = await issue(db_session, world, project, "Indexed item")
        await embed(db_session, model, item, [1.0, 0.0, 0.0, 0.0])
        await refresh_vectors(db_session, model.id, project_id=project.id)

    rows = await vectors.entity_neighbours(
        db_session,
        model.id,
        project_id=world.home.id,
        candidates=2,
        min_items=1,
        peer_ids=(world.hidden.id, extra.id),
    )
    assert {row.other_project_id for row in rows} == {world.hidden.id}


async def test_cross_project_decision_checks_the_acting_principals_target_permission(db_session, world, keyword_pair):
    from specivo.services import acting_principal
    from tests.factories.user import UserFactory

    root, target = keyword_pair
    await _enable_pair(db_session, world)
    agent = UserFactory.build(
        login="suggestions_agent", status="active", is_service_account=True, works_for_id=world.reader.id
    )
    db_session.add(agent)
    await db_session.flush()
    for project in (world.home, world.hidden):
        await grant(db_session, agent, project, ["view_issues", "manage_issue_relations"])
    await add_permission(db_session, world.reader, world.home, "manage_issue_relations")
    await grant(db_session, world.reader, world.hidden, ["view_issues"])
    with acting_principal.as_account(agent), pytest.raises(acting_principal.OnBehalfOfError):
        await decide(db_session, agent, "dismiss", key(root), key(target))
