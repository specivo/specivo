"""Link provenance in graph reads, and confirming or rejecting a link (``POST /api/v1/links/confirm/``, ``/reject/``).

Reads: every stored edge has an ``id`` and ``provenance`` (origin, who, the
agent, for whom, the confirmation), edges read live have ``provenance: null``,
and a reader who may not be shown people gets no names.

Review: a person in a browser session confirms (``confirmed``); a login token
sent as ``Authorization: Bearer`` is no browser: it needs the agent setting like
a key and records the channel as unknown, and it cannot switch that setting on;
a key confirms only when
the project allows it (``agent_confirmed``, also on behalf of a person); an
explicit link is 422 ``not_confirmable``; an edge the caller may not see is
404 exactly like a missing one; a member without the permission is 403, and so
is an agent whose person could not do it. Each check reads the stored row and
the edge read again, not just the status code.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.models.agent_session import AgentSession
from specivo.models.concept import ConceptMention
from specivo.models.entity_link import EntityLink
from specivo.models.relation import IssueRelation
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.api_key_service import ApiKeyService
from specivo.services.entity_link_query import apply_filter, parse_filter
from specivo.services.link_provenance import shape_for
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import ServiceAccountFactory
from tests.integration.link_graph_helpers import grant, issue, links, rebuild
from tests.integration.link_review_helpers import (
    Cast,
    add_permissions,
    allow_agents,
    build_cast,
    mention,
    stored,
    use_browser,
    use_key,
    use_login_token,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "LRA")


def _edge(data: dict, edge_id: str) -> dict:
    return next(edge for edge in data["edges"] if edge.get("id") == edge_id)


async def _links_of(client, ref: str, kinds: str = "mention,relation,mentions,child,parent") -> dict:
    resp = await client.get(f"/api/v1/issues/{ref}/links/", params={"kinds": kinds})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _review(client, op: str, edge: str):
    return await client.post(f"/api/v1/links/{op}/", json={"edge": edge})


# -- reads -------------------------------------------------------------------


async def test_each_origin_has_its_read_shape(client, db_session, cast):
    db, world = db_session, cast.world
    target = await issue(db, world, world.home, "Target")
    child = await issue(db, world, world.home, "Child")
    root = await issue(db, world, world.home, "Root", f"See {target.display_key}")
    child.parent_id = root.id
    await rebuild(db, root)
    key, _raw = await ApiKeyService().create_key(db, user_id=cast.bot.id, name="night shift")
    agent_session = AgentSession(api_key_id=key.id, user_id=cast.bot.id, client_name="claude-code")
    db.add(agent_session)
    await db.flush()
    by_person = IssueRelation(
        issue_from_id=root.id, issue_to_id=child.id, relation_type="blocks", origin="person", created_by_id=cast.alex.id
    )
    by_agent = IssueRelation(
        issue_from_id=root.id,
        issue_to_id=target.id,
        relation_type="relates",
        origin="agent",
        created_by_id=cast.bot.id,
        created_via_api_key_id=key.id,
        created_agent_session_id=agent_session.id,
        created_on_behalf_of_id=cast.alex.id,
    )
    db.add_all([by_person, by_agent])
    await db.commit()
    started = await mention(db, root, "Ledger", on_behalf_of=cast.priya)
    swept = await mention(db, root, "Billing", autonomous=True)
    old = await mention(db, root, "Invoices")

    await use_key(client, db, cast.alex)
    data = await _links_of(client, root.display_key)

    text = next(e for e in data["edges"] if e["kind"] == "mention")
    assert text["id"].startswith("link:")
    assert text["provenance"]["origin"] == "text"
    assert text["provenance"]["by"] == world.admin.login  # the author of the description
    assert text["provenance"]["confirmation"] == "explicit"

    person = _edge(data, f"relation:{by_person.id}")["provenance"]
    assert person == {"origin": "person", "by": cast.alex.login, "confirmation": "explicit"}
    agent = _edge(data, f"relation:{by_agent.id}")["provenance"]
    assert agent["origin"] == "agent"
    assert agent["by"] == cast.bot.login
    # The key's label is its owner's (and an administrator's) to see; others get the client only.
    assert agent["agent"] == {"client": "claude-code"}
    for owner_or_admin in (cast.bot, world.admin):
        shape = await shape_for(db, owner_or_admin, by_agent)
        assert shape["agent"] == {"client": "claude-code", "key": "night shift"}
    assert agent["on_behalf_of"] == cast.alex.login

    llm = _edge(data, f"mention:{started.id}")["provenance"]
    assert llm["origin"] == "llm" and llm["detail"] == "small-model"
    assert llm["on_behalf_of"] == cast.priya.login and llm["confirmation"] == "unconfirmed"
    assert _edge(data, f"mention:{swept.id}")["provenance"]["autonomous"] is True
    assert _edge(data, f"mention:{old.id}")["provenance"]["on_behalf_of"] == "unknown"

    # A parent/child edge has no row: no id, provenance null.
    hierarchy = [e for e in data["edges"] if e["kind"] in ("child", "parent")]
    assert hierarchy and all(e["provenance"] is None and e.get("id") is None for e in hierarchy)


async def test_the_anonymous_reader_is_shown_no_people(db_session, cast):
    db, world = db_session, cast.world
    world.home.is_public = True
    await set_anonymous_permissions(db, world.home, ["view_issues"], world.admin)
    await set_anonymous_access_enabled(db, True, world.admin, confirmed_projects=[world.home.key])
    await db.commit()
    anonymous = await get_anonymous_user(db)
    assert anonymous is not None
    other = await issue(db, world, world.home, "Other")
    root = await issue(db, world, world.home, "Public root", f"See {other.display_key}")
    await rebuild(db, root)
    row = await mention(db, root, "Ledger", on_behalf_of=cast.alex)
    row.confirmed_by_id = cast.alex.id
    await db.commit()

    graph = await links.get_links(db, anonymous, ("issue", root.id), window=TimeWindow())
    shapes = [edge.provenance for edge in graph.edges if edge.provenance is not None]
    assert {shape["origin"] for shape in shapes} == {"text", "llm"}
    for shape in shapes:
        assert not {"by", "agent", "on_behalf_of", "confirmed_by", "confirmed_on_behalf_of"} & shape.keys()

    shape = await shape_for(db, anonymous, row)
    assert shape["origin"] == "llm"
    assert not {"by", "agent", "on_behalf_of", "confirmed_by", "confirmed_on_behalf_of"} & shape.keys()
    # The same row names Alex to a member.
    assert (await shape_for(db, cast.priya, row))["on_behalf_of"] == cast.alex.login


# -- confirm and reject ----------------------------------------------------------


async def test_a_person_confirms_in_a_signed_in_session(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger", on_behalf_of=cast.alex)
    await use_browser(client, cast.alex)

    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["changed"] is True
    assert body["provenance"]["confirmation"] == "confirmed"
    assert body["provenance"]["confirmed_by"] == cast.alex.login
    saved = await stored(db, ConceptMention, row.id)
    assert saved.confirmed_by_id == cast.alex.id and saved.confirmed_via_api_key_id is None
    first_at = saved.confirmed_at
    assert first_at is not None
    edge = _edge(await _links_of(client, root.display_key), f"mention:{row.id}")
    assert edge["provenance"]["confirmation"] == "confirmed"

    # Confirming again changes nothing, not even the time.
    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200 and resp.json()["changed"] is False
    assert (await stored(db, ConceptMention, row.id)).confirmed_at == first_at

    audit = (
        (
            await db.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(SecurityAuditLog.event_type == AuditEvent.LINK_CONFIRMED)
                )
            )
        )
        .scalars()
        .all()
    )
    assert [(a.user_id, a.details["edge"]) for a in audit] == [(cast.alex.id, f"mention:{row.id}")]


async def test_a_rejected_mention_leaves_the_reads_and_can_be_confirmed_again(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    await use_browser(client, cast.alex)

    resp = await _review(client, "reject", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["provenance"]["confirmation"] == "rejected"
    assert (await stored(db, ConceptMention, row.id)).rejected_at is not None
    data = await _links_of(client, root.display_key)
    assert all(e["kind"] != "mentions" for e in data["edges"])
    assert all(not n["ref"].startswith("concept:") for n in data["nodes"])

    # Rejecting again is a no-op; confirming brings it back as a person's.
    again = await _review(client, "reject", f"mention:{row.id}")
    assert again.status_code == 200 and again.json()["changed"] is False
    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200 and resp.json()["provenance"]["confirmation"] == "confirmed"
    saved = await stored(db, ConceptMention, row.id)
    assert saved.rejected_at is None and saved.confirmed_by_id == cast.alex.id
    assert _edge(await _links_of(client, root.display_key), f"mention:{row.id}")


async def test_an_explicit_link_is_not_confirmable(client, db_session, cast):
    db, world = db_session, cast.world
    target = await issue(db, world, world.home, "Target")
    root = await issue(db, world, world.home, "Root", f"See {target.display_key}")
    await rebuild(db, root)
    relation = IssueRelation(
        issue_from_id=root.id,
        issue_to_id=target.id,
        relation_type="relates",
        origin="person",
        created_by_id=cast.alex.id,
    )
    db.add(relation)
    await db.commit()
    await use_browser(client, cast.alex)
    text = next(e for e in (await _links_of(client, root.display_key))["edges"] if e["kind"] == "mention")

    for op, edge in (("confirm", text["id"]), ("reject", text["id"]), ("confirm", f"relation:{relation.id}")):
        resp = await _review(client, op, edge)
        assert resp.status_code == 422, resp.text
        assert resp.json()["errors"][0]["code"] == "not_confirmable"
    assert (await stored(db, IssueRelation, relation.id)).confirmed_at is None


async def test_an_edge_the_caller_may_not_see_answers_like_a_missing_one(client, db_session, cast):
    db, world = db_session, cast.world
    # Another user's private issue in Alex's own project, and an issue of a project Alex is not in.
    private = await issue(db, world, world.home, "Quiet harbour plan", private=True)
    elsewhere = await issue(db, world, world.hidden, "Elsewhere plan")
    world.hidden.settings = {"concept_extraction": True}
    await db.commit()
    hidden_rows = [await mention(db, private, "Ledger"), await mention(db, elsewhere, "Ledger")]
    await use_browser(client, cast.alex)

    missing = await _review(client, "confirm", "mention:999999999")
    assert missing.status_code == 404
    for row in hidden_rows:
        for op in ("confirm", "reject"):
            resp = await _review(client, op, f"mention:{row.id}")
            assert resp.status_code == 404
            assert resp.json() == missing.json()
            assert private.display_key not in resp.text and elsewhere.display_key not in resp.text
        saved = await stored(db, ConceptMention, row.id)
        assert saved.confirmed_at is None and saved.rejected_at is None


async def test_a_member_without_the_permission_is_refused(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    await use_browser(client, cast.priya)  # may read the issue, not edit it

    for op in ("confirm", "reject"):
        resp = await _review(client, op, f"mention:{row.id}")
        assert resp.status_code == 403, resp.text
        assert resp.json()["errors"][0]["code"] == "permission_denied"
    saved = await stored(db, ConceptMention, row.id)
    assert saved.confirmed_at is None and saved.rejected_at is None


async def test_a_key_confirms_only_when_the_project_allows_agents(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    key_id = await use_key(client, db, cast.alex)

    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 403
    assert resp.json()["errors"][0]["code"] == "agent_confirm_not_allowed"
    assert (await stored(db, ConceptMention, row.id)).confirmed_at is None

    await allow_agents(db, world.home)
    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    shape = resp.json()["provenance"]
    assert shape["confirmation"] == "agent_confirmed"
    assert shape["confirmed_on_behalf_of"] == cast.alex.login
    saved = await stored(db, ConceptMention, row.id)
    assert saved.confirmed_via_api_key_id == key_id and saved.confirmed_on_behalf_of_id == cast.alex.id

    # The same confirm clicked by Alex in the browser makes it a person's.
    await use_browser(client, cast.alex)
    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200 and resp.json()["changed"] is True
    assert resp.json()["provenance"]["confirmation"] == "confirmed"
    edge = _edge(await _links_of(client, root.display_key), f"mention:{row.id}")
    assert edge["provenance"]["confirmation"] == "confirmed"


async def test_an_agent_is_refused_what_its_person_cannot_see(client, db_session, cast):
    db, world = db_session, cast.world
    helper = ServiceAccountFactory.build(login="lra_helper", status="active", works_for_id=cast.priya.id)
    db.add(helper)
    await db.commit()
    await grant(db, helper, world.home, ["view_issues", "edit_issues"])
    await add_permissions(db, cast.priya, world.home, ["edit_issues"])
    await allow_agents(db, world.home)
    # Private and assigned to the agent: Priya does not see it, so her agent does not either (404, as missing).
    private = await issue(db, world, world.home, "Agent's own plan", private=True)
    private.assigned_to_id = helper.id
    await db.commit()
    row = await mention(db, private, "Ledger")
    await use_key(client, db, helper)

    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 404, resp.text
    assert private.display_key not in resp.text
    assert (await stored(db, ConceptMention, row.id)).confirmed_at is None


async def test_a_project_limited_key_cannot_confirm_in_another_project(client, db_session, cast):
    db, world = db_session, cast.world
    await grant(db, cast.alex, world.hidden, ["view_issues", "edit_issues"])
    world.hidden.settings = {"concept_extraction": True}
    await allow_agents(db, world.hidden)
    await allow_agents(db, world.home)
    elsewhere = await issue(db, world, world.hidden, "Elsewhere")
    row = await mention(db, elsewhere, "Ledger")
    await use_key(client, db, cast.alex, scopes={"projects": [world.home.key]})

    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 404, resp.text
    assert (await stored(db, ConceptMention, row.id)).confirmed_at is None


async def test_the_agent_setting_is_switched_on_by_a_person_only(client, db_session, cast):
    db, world = db_session, cast.world
    await add_permissions(db, cast.alex, world.home, ["manage_project"])
    await use_key(client, db, cast.alex)
    resp = await client.patch(f"/api/v1/projects/{world.home.key}/", json={"ai_agent_confirm": True})
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "api_key_not_allowed"

    await use_browser(client, cast.alex)
    resp = await client.patch(f"/api/v1/projects/{world.home.key}/", json={"ai_agent_confirm": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ai_agent_confirm"] is True
    # A key may switch it off again.
    await use_key(client, db, cast.alex)
    resp = await client.patch(f"/api/v1/projects/{world.home.key}/", json={"ai_agent_confirm": False})
    assert resp.status_code == 200 and resp.json()["ai_agent_confirm"] is False


async def test_a_login_token_is_not_a_browser_for_confirming(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    await use_login_token(client, cast.alex)

    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "agent_confirm_not_allowed"
    assert (await stored(db, ConceptMention, row.id)).confirmed_at is None

    await allow_agents(db, world.home)
    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["provenance"]["confirmation"] == "confirmed_channel_unknown"
    saved = await stored(db, ConceptMention, row.id)
    assert saved.confirmed_by_id == cast.alex.id
    assert saved.confirmed_via_api_key_id is None and saved.confirmed_channel_unknown is True

    # The browser session makes it the person's own confirmation.
    await use_browser(client, cast.alex)
    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200 and resp.json()["changed"] is True
    assert resp.json()["provenance"]["confirmation"] == "confirmed"


async def test_a_login_token_cannot_switch_the_agent_setting_on(client, db_session, cast):
    db, world = db_session, cast.world
    await add_permissions(db, cast.alex, world.home, ["manage_project"])
    await use_login_token(client, cast.alex)
    resp = await client.patch(f"/api/v1/projects/{world.home.key}/", json={"ai_agent_confirm": True})
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "api_key_not_allowed"
    await db.refresh(world.home)
    assert not (world.home.settings or {}).get("ai_agent_confirm")


async def test_malformed_edges_are_refused(client, db_session, cast):
    await use_browser(client, cast.alex)
    for edge in ("mention", "mention:x", "passage:1", "", "mention:-1"):
        resp = await _review(client, "confirm", edge)
        assert resp.status_code == 422, (edge, resp.text)


# -- filters ---------------------------------------------------------------------


async def test_the_confirmed_and_origin_filters_keep_the_matching_edges(db_session, cast):
    db, world = db_session, cast.world
    target = await issue(db, world, world.home, "Target")
    root = await issue(db, world, world.home, "Root", f"See {target.display_key}")
    await rebuild(db, root)
    waiting = await mention(db, root, "Ledger")
    by_agent = await mention(db, root, "Billing")
    by_agent_alone = await mention(db, root, "Invoices")
    key, _raw = await ApiKeyService().create_key(db, user_id=cast.alex.id, name="laptop")
    from specivo.core.utils import utcnow

    by_agent.confirmed_by_id = cast.alex.id
    by_agent.confirmed_via_api_key_id = key.id
    by_agent.confirmed_on_behalf_of_id = cast.alex.id
    by_agent.confirmed_at = utcnow()
    by_agent_alone.confirmed_by_id = cast.loner.id
    by_agent_alone.confirmed_via_api_key_id = key.id
    by_agent_alone.confirmed_at = utcnow()
    await db.commit()

    async def kept(flt: dict) -> set[str]:
        graph = await links.get_links(db, cast.alex, ("issue", root.id), window=TimeWindow())
        await apply_filter(db, cast.alex, graph, parse_filter(flt))
        return {edge.id or edge.kind for edge in graph.edges}

    text_ids = await kept({"origin": ["text"]})
    assert len(text_ids) == 1 and next(iter(text_ids)).startswith("link:")
    text_id = next(iter(text_ids))
    assert await kept({"confirmed": True}) == {text_id, f"mention:{by_agent.id}", f"mention:{by_agent_alone.id}"}
    assert await kept({"confirmed": "agent_for_user"}) == {text_id, f"mention:{by_agent.id}"}
    assert await kept({"confirmed": "person"}) == {text_id}
    assert await kept({"confirmed": False}) == {f"mention:{waiting.id}"}
    assert await kept({"origin": "llm", "confirmed": False}) == {f"mention:{waiting.id}"}
    with pytest.raises(ValueError, match="origin"):
        parse_filter({"origin": ["guess"]})
    with pytest.raises(ValueError, match="confirmed"):
        parse_filter({"confirmed": "maybe"})


# -- an edge between two projects -----------------------------------------------------


async def _cross_project_relation(db: AsyncSession, cast: Cast) -> tuple[IssueRelation, str]:
    """An unconfirmed accepted-suggestion relation from an issue of home to one of the other project."""
    world = cast.world
    here = await issue(db, world, world.home, "Here")
    there = await issue(db, world, world.hidden, "There")
    relation = IssueRelation(
        issue_from_id=here.id,
        issue_to_id=there.id,
        relation_type="relates",
        origin="similarity",
        origin_detail="keyword",
    )
    db.add(relation)
    await db.commit()
    return relation, here.display_key


async def test_a_key_confirm_needs_the_agent_setting_in_both_projects(client, db_session, cast):
    db, world = db_session, cast.world
    await grant(db, cast.alex, world.hidden, ["view_issues", "manage_issue_relations"])
    relation, _ref = await _cross_project_relation(db, cast)
    await allow_agents(db, world.home)
    await allow_agents(db, world.hidden, False)
    await use_key(client, db, cast.alex)

    resp = await _review(client, "confirm", f"relation:{relation.id}")
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "agent_confirm_not_allowed"
    assert (await stored(db, IssueRelation, relation.id)).confirmed_at is None

    await allow_agents(db, world.hidden)
    resp = await _review(client, "confirm", f"relation:{relation.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["provenance"]["confirmation"] == "agent_confirmed"


async def test_the_permission_on_one_end_only_is_not_enough(client, db_session, cast):
    db, world = db_session, cast.world
    # Alex may link in home, and only read the other project.
    await grant(db, cast.alex, world.hidden, ["view_issues"])
    relation, _ref = await _cross_project_relation(db, cast)
    target = await issue(db, world, world.hidden, "Target there")
    source = await issue(db, world, world.home, "Rule source", f"See {target.display_key}")
    await rebuild(db, source)
    link = (await db.execute(select(EntityLink).where(EntityLink.source_issue_id == source.id))).scalar_one()
    link.origin = "rule"
    link.origin_detail = "glossary"
    await db.commit()
    await use_browser(client, cast.alex)

    for edge in (f"relation:{relation.id}", f"link:{link.id}"):
        resp = await _review(client, "confirm", edge)
        assert resp.status_code == 403, (edge, resp.text)
        assert resp.json()["errors"][0]["code"] == "permission_denied"
    assert (await stored(db, IssueRelation, relation.id)).confirmed_at is None
    assert (await stored(db, EntityLink, link.id)).confirmed_at is None

    # With the permission in both projects, both confirm.
    await add_permissions(db, cast.alex, world.hidden, ["edit_issues", "manage_issue_relations"])
    for edge in (f"relation:{relation.id}", f"link:{link.id}"):
        resp = await _review(client, "confirm", edge)
        assert resp.status_code == 200, (edge, resp.text)
        assert resp.json()["provenance"]["confirmation"] == "confirmed"


# -- agents rejecting, state changes, the agent's person ---------------------------------


async def test_a_key_rejects_only_when_the_project_allows_agents(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    await use_key(client, db, cast.alex)

    resp = await _review(client, "reject", f"mention:{row.id}")
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "agent_confirm_not_allowed"
    assert (await stored(db, ConceptMention, row.id)).rejected_at is None

    await allow_agents(db, world.home)
    resp = await _review(client, "reject", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    assert (await stored(db, ConceptMention, row.id)).rejected_at is not None


async def test_the_confirmation_states_move_as_documented(client, db_session, cast):
    db, world = db_session, cast.world
    await allow_agents(db, world.home)
    root = await issue(db, world, world.home, "Root")
    by_agent = await mention(db, root, "Ledger")
    by_old_accept = await mention(db, root, "Billing")
    by_old_accept.confirmed_at = by_old_accept.created_at
    by_old_accept.confirmed_channel_unknown = True
    await db.commit()

    # An agent's confirm, then the same again: no change, same time.
    await use_key(client, db, cast.alex)
    first = await _review(client, "confirm", f"mention:{by_agent.id}")
    assert first.json()["provenance"]["confirmation"] == "agent_confirmed"
    at = (await stored(db, ConceptMention, by_agent.id)).confirmed_at
    again = await _review(client, "confirm", f"mention:{by_agent.id}")
    assert again.json()["changed"] is False
    assert (await stored(db, ConceptMention, by_agent.id)).confirmed_at == at
    # An agent does not overwrite an accept from before provenance; a person does.
    assert (await _review(client, "confirm", f"mention:{by_old_accept.id}")).json()["changed"] is False
    await use_browser(client, cast.alex)
    resp = await _review(client, "confirm", f"mention:{by_old_accept.id}")
    assert resp.json()["changed"] is True and resp.json()["provenance"]["confirmation"] == "confirmed"
    # Rejecting a confirmed mention clears the confirmation.
    resp = await _review(client, "reject", f"mention:{by_old_accept.id}")
    assert resp.json()["provenance"]["confirmation"] == "rejected"
    saved = await stored(db, ConceptMention, by_old_accept.id)
    assert saved.confirmed_at is None and saved.confirmed_by_id is None and not saved.confirmed_channel_unknown


async def test_an_agent_is_refused_an_edge_whose_far_end_its_person_cannot_see(client, db_session, cast):
    db, world = db_session, cast.world
    await allow_agents(db, world.home)
    here = await issue(db, world, world.home, "Here")
    # Private and assigned to the agent: Alex (its person) does not see it, so the agent does not either.
    secret = await issue(db, world, world.home, "Agent's own plan", private=True)
    secret.assigned_to_id = cast.bot.id
    relation = IssueRelation(
        issue_from_id=here.id, issue_to_id=secret.id, relation_type="relates", origin="rule", origin_detail="glossary"
    )
    db.add(relation)
    await db.commit()
    await use_key(client, db, cast.bot)

    resp = await _review(client, "confirm", f"relation:{relation.id}")
    assert resp.status_code == 404, resp.text
    assert secret.display_key not in resp.text and "Agent's own plan" not in resp.text
    assert (await stored(db, IssueRelation, relation.id)).confirmed_at is None


async def test_the_switch_of_the_agent_setting_is_audited(client, db_session, cast):
    db, world = db_session, cast.world
    await add_permissions(db, cast.alex, world.home, ["manage_project"])
    await use_browser(client, cast.alex)
    resp = await client.patch(f"/api/v1/projects/{world.home.key}/", json={"ai_agent_confirm": True})
    assert resp.status_code == 200, resp.text
    rows = (
        (
            await db.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == AuditEvent.PROJECT_AGENT_CONFIRM_CHANGED
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    assert [(r.user_id, r.details["old"], r.details["new"]) for r in rows] == [(cast.alex.id, False, True)]


# -- who rejected, and refusals in the audit log --------------------------------


async def _denied(db: AsyncSession, user_id: int, edge: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == str(AuditEvent.ACCESS_DENIED), SecurityAuditLog.user_id == user_id)
        .order_by(SecurityAuditLog.id)
    )
    return [row for row in (await db.execute(stmt)).scalars() if row.details.get("edge") == edge]


async def test_a_rejected_mention_says_who_rejected_it_until_it_is_confirmed(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    await allow_agents(db, world.home)
    key_id = await use_key(client, db, cast.alex)

    resp = await _review(client, "reject", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    shape = resp.json()["provenance"]
    assert shape["rejected_by"] == cast.alex.login and shape["rejected_at"]
    saved = await stored(db, ConceptMention, row.id)
    assert saved.rejected_by_id == cast.alex.id and saved.rejected_via_api_key_id == key_id
    # A person's own key acts for nobody else: no person is recorded (as on the audit row).
    assert saved.rejected_on_behalf_of_id is None

    await use_browser(client, cast.alex)
    resp = await _review(client, "confirm", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    assert "rejected_by" not in resp.json()["provenance"]
    saved = await stored(db, ConceptMention, row.id)
    assert (saved.rejected_at, saved.rejected_by_id, saved.rejected_via_api_key_id) == (None, None, None)
    assert saved.rejected_on_behalf_of_id is None


async def test_an_agent_working_for_a_person_records_that_person_on_a_rejection(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    await allow_agents(db, world.home)
    key_id = await use_key(client, db, cast.bot)

    resp = await _review(client, "reject", f"mention:{row.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["provenance"]["rejected_on_behalf_of"] == cast.alex.login
    saved = await stored(db, ConceptMention, row.id)
    assert (saved.rejected_by_id, saved.rejected_via_api_key_id) == (cast.bot.id, key_id)
    assert saved.rejected_on_behalf_of_id == cast.alex.id


async def test_refused_reviews_are_audited_and_throttled(client, db_session, cast):
    db, world = db_session, cast.world
    root = await issue(db, world, world.home, "Root")
    row = await mention(db, root, "Ledger")
    edge = f"mention:{row.id}"

    await use_browser(client, cast.priya)  # may read the issue, not edit it
    for _ in range(3):
        assert (await _review(client, "reject", edge)).status_code == 403
    rows = await _denied(db, cast.priya.id, edge)
    assert len(rows) == 1  # the repeats are counted, not written
    assert rows[0].details["reason"] == "permission_denied" and rows[0].permission == "edit_issues"
    assert rows[0].resource_type == "concept_mention" and rows[0].resource_id == row.id
    assert rows[0].project_id == world.home.id

    key_id = await use_key(client, db, cast.alex)
    assert (await _review(client, "confirm", edge)).status_code == 403
    rows = await _denied(db, cast.alex.id, edge)
    assert len(rows) == 1
    assert rows[0].details["reason"] == "agent_confirm_not_allowed" and rows[0].details["api_key_id"] == key_id
