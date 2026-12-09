"""Adding and removing typed links directly (``typed_link_service``), read back from the database and the graph.

Every check re-reads what was stored: the row, its provenance, the graph from
the other end, the suggestion of the pair. No embedding model is configured:
the one suggestion row a test needs points at a model that is not the default.
The permission cases use non-admin users, since an administrator passes every
check.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.link_suggestion import EntitySuggestion, pair_key
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.acting_principal import OnBehalfOfError
from specivo.services.api_key_service import ApiKeyService
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.provenance import describe
from specivo.services.typed_link_service import LinkExistsError, add_typed_link, remove_typed_link
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_EDITING = ["view_issues", "view_wiki", "edit_issues", "manage_wiki"]
_service = EntityLinkService()


class Cast:
    def __init__(self, world: World, alex: User, priya: User) -> None:
        self.world = world
        self.alex = alex  # may edit issues and pages in home
        self.priya = priya  # may only read them


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    world = await build_world(db_session, "TLS")
    alex = UserFactory.build(login="tls_alex", status="active")
    priya = UserFactory.build(login="tls_priya", status="active")
    db_session.add_all([alex, priya])
    await db_session.commit()
    await grant(db_session, alex, world.home, _EDITING)
    await grant(db_session, priya, world.home, ["view_issues", "view_wiki"])
    return Cast(world, alex, priya)


async def _typed_rows(db: AsyncSession) -> list[EntityLink]:
    stmt = select(EntityLink).where(EntityLink.kind == KIND_TYPED_LINK).execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars())


async def _typed_edges(db: AsyncSession, user: User, root: tuple[str, int]) -> list[tuple[str, str, str | None]]:
    graph = await _service.get_links(db, user, root, kinds=[KIND_TYPED_LINK])
    return [(edge.source, edge.target, edge.label) for edge in graph.edges]


async def test_a_person_adds_a_link_that_shows_from_both_ends(db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Billing spec")
    target = await issue(db, world, world.home, "Export invoices")
    with acting_principal.signed_in(cast.alex.id):
        added = await _service.add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("issue", target.id), "documents")
    await db.commit()

    (row,) = await _typed_rows(db)
    assert added.edge == f"link:{row.id}"
    assert (row.source_wiki_page_id, row.target_issue_id, row.link_type) == (spec.id, target.id, "documents")
    assert (row.origin, row.created_by_id, row.created_via_api_key_id) == ("person", cast.alex.id, None)
    assert describe(row)["confirmation"] == "explicit"
    spec_ref = f"wiki:{world.home.key}/{spec.slug}"
    edge = (spec_ref, target.display_key, "documents")
    # Read from the page, and again from the issue by a reader who may only view.
    assert await _typed_edges(db, cast.alex, ("wiki_page", spec.id)) == [edge]
    assert await _typed_edges(db, cast.priya, ("issue", target.id)) == [edge]


async def test_an_agent_through_a_person_s_key_is_stamped_with_the_key(db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Ledger notes")
    target = await issue(db, world, world.home, "Ledger")
    key, _raw = await ApiKeyService().create_key(db, user_id=cast.alex.id, name="laptop")
    await db.commit()
    with acting_principal.bound(acting_principal.resolve(cast.alex, key)):
        await add_typed_link(db, cast.alex, ("issue", target.id), ("wiki_page", spec.id), "implements")
    await db.commit()
    (row,) = await _typed_rows(db)
    assert (row.origin, row.created_by_id, row.created_via_api_key_id) == ("agent", cast.alex.id, key.id)
    assert row.created_on_behalf_of_id == cast.alex.id


async def test_the_same_pair_either_way_is_link_exists(db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Retry policy")
    target = await issue(db, world, world.home, "Retries")
    with acting_principal.signed_in(cast.alex.id):
        first = await add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("issue", target.id), "documents")
        await db.commit()
        first_edge = first.edge
        for source, other, link_type in (
            (("wiki_page", spec.id), ("issue", target.id), "documents"),
            (("issue", target.id), ("wiki_page", spec.id), "implements"),
        ):
            with pytest.raises(LinkExistsError) as exc:
                await add_typed_link(db, cast.alex, source, other, link_type)
            assert exc.value.code == "link_exists"
            assert exc.value.details == {"edge": first_edge}
            await db.rollback()
            await db.refresh(cast.alex)
    assert len(await _typed_rows(db)) == 1


async def test_two_issues_point_at_relations_and_an_unknown_type_lists_the_values(db_session, cast):
    db, world = db_session, cast.world
    a = await issue(db, world, world.home, "Alpha")
    b = await issue(db, world, world.home, "Beta")
    spec = await page(db, world, world.home, "Alpha spec")
    with pytest.raises(ValidationError) as exc:
        await add_typed_link(db, cast.alex, ("issue", a.id), ("issue", b.id), "documents")
    assert "relation" in exc.value.message
    with pytest.raises(ValidationError) as exc:
        await add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("issue", a.id), "explains")
    assert exc.value.field == "link_type"
    for value in ("documents", "implements", "decided_in", "supersedes", "see_also"):
        assert value in exc.value.message
    with pytest.raises(ValidationError):
        await add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("wiki_page", spec.id), "see_also")
    assert await _typed_rows(db) == []


async def test_a_cross_project_pair_is_allowed_when_both_ends_are_visible(db_session, cast):
    db, world = db_session, cast.world
    await grant(db, cast.alex, world.hidden, ["view_issues", "view_wiki"])
    spec = await page(db, world, world.home, "Shared contract")
    elsewhere = await issue(db, world, world.hidden, "Partner side")
    with acting_principal.signed_in(cast.alex.id):
        await add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("issue", elsewhere.id), "see_also")
    await db.commit()
    (row,) = await _typed_rows(db)
    assert (row.source_project_id, row.target_project_id) == (world.home.id, world.hidden.id)
    assert await _typed_edges(db, cast.alex, ("issue", elsewhere.id)) == [
        (f"wiki:{world.home.key}/{spec.slug}", elsewhere.display_key, "see_also")
    ]


async def test_permission_and_visibility(db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Runbook")
    target = await issue(db, world, world.home, "Rotate keys")
    hidden = await issue(db, world, world.hidden, "Quiet harbour plan")
    # Priya may see both ends but not edit the source.
    with pytest.raises(PermissionDeniedError):
        await add_typed_link(db, cast.priya, ("wiki_page", spec.id), ("issue", target.id), "documents")
    # Alex may edit the source but not see the target: not found, and the answer names nothing.
    with pytest.raises(NotFoundError) as exc:
        await add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("issue", hidden.id), "documents")
    assert hidden.display_key not in exc.value.message and "harbour" not in exc.value.message
    assert await _typed_rows(db) == []


async def test_a_pending_suggestion_of_the_pair_is_marked_accepted(db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Search spec")
    target = await issue(db, world, world.home, "Search filters")
    # A suggestion left by a model that is no longer the default: none is configured now.
    model = EmbeddingModel(name="tls-old", provider="mock", model_name="tls-old-8", dimensions=8, is_default=False)
    db.add(model)
    await db.flush()
    first, second = pair_key(("issue", target.id), ("wiki_page", spec.id))
    suggestion = EntitySuggestion(
        project_id=world.home.id,
        model_id=model.id,
        source_issue_id=first[1],
        target_wiki_page_id=second[1],
        score=0.91,
    )
    db.add(suggestion)
    await db.commit()
    with acting_principal.signed_in(cast.alex.id):
        added = await add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("issue", target.id), "documents")
        await db.commit()
        await db.refresh(suggestion)
        assert (suggestion.status, suggestion.decided_by_id) == ("accepted", cast.alex.id)
        await remove_typed_link(db, cast.alex, added.link.id)
    await db.commit()
    await db.refresh(suggestion)
    # Removing the link keeps the decision, so the pair is not suggested again.
    assert suggestion.status == "accepted"
    assert await _typed_rows(db) == []


async def test_removing_needs_the_source_permission_and_sees_only_visible_links(db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Archive policy")
    target = await issue(db, world, world.home, "Archive")
    with acting_principal.signed_in(cast.alex.id):
        added = await add_typed_link(db, cast.alex, ("wiki_page", spec.id), ("issue", target.id), "documents")
    await db.commit()
    with pytest.raises(PermissionDeniedError):
        await remove_typed_link(db, cast.priya, added.link.id)
    outsider = UserFactory.build(login="tls_outsider", status="active")
    db.add(outsider)
    await db.commit()
    with pytest.raises(NotFoundError):
        await remove_typed_link(db, outsider, added.link.id)
    with pytest.raises(NotFoundError):
        await remove_typed_link(db, cast.alex, added.link.id + 100_000)
    assert len(await _typed_rows(db)) == 1
    with acting_principal.signed_in(cast.alex.id):
        await remove_typed_link(db, cast.alex, added.link.id)
    await db.commit()
    assert await _typed_rows(db) == []
    assert await _typed_edges(db, cast.alex, ("issue", target.id)) == []


async def test_a_service_account_is_refused_what_its_person_may_not_do(db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Onboarding")
    target = await issue(db, world, world.home, "Welcome mail")
    bot = ServiceAccountFactory.build(login="tls_bot", status="active", works_for_id=cast.priya.id)
    db.add(bot)
    await db.commit()
    await grant(db, bot, world.home, _EDITING)
    key, _raw = await ApiKeyService().create_key(db, user_id=bot.id, name="bot")
    await db.commit()
    page_end, issue_end = ("wiki_page", spec.id), ("issue", target.id)
    with acting_principal.bound(acting_principal.resolve(bot, key)), pytest.raises(OnBehalfOfError) as exc:
        await add_typed_link(db, bot, page_end, issue_end, "documents")
    assert exc.value.code == "on_behalf_of_not_permitted"
    await db.rollback()
    count = await db.scalar(select(func.count(EntityLink.id)).where(EntityLink.kind == KIND_TYPED_LINK))
    assert count == 0
    # Nor may it remove a link Alex made.
    for row in (cast.alex, bot, key):
        await db.refresh(row)
    with acting_principal.signed_in(cast.alex.id):
        added = await add_typed_link(db, cast.alex, page_end, issue_end, "documents")
    await db.commit()
    link_id = added.link.id
    with acting_principal.bound(acting_principal.resolve(bot, key)), pytest.raises(OnBehalfOfError):
        await remove_typed_link(db, bot, link_id)
    await db.rollback()
    assert [row.id for row in await _typed_rows(db)] == [link_id]
