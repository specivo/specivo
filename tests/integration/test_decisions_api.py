"""The decision log over REST: CRUD, numbering, supersede, links, filters, sources and the access matrix.

Driven as non-admin users (an admin bypasses the roles): a recorder
(``manage_decisions``), a reader of issues only, a reader of the wiki only, a
manager (``*``), a non-member, a key limited to another project, a request
without credentials, and agents working for a person or for nobody. A
refusal never shows a decision's title, and a source or link target the
reader may not open is absent from the JSON (no ref, no title).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AnonymousAccessDeniedError
from specivo.models.decision import Decision, DecisionLink
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import decision_access, decision_relations
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.services.ref_resolution import resolve_refs
from tests.factories.user import UserFactory
from tests.integration.decision_world import World, build_world, call, record

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TITLE = "Use PostgreSQL"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "DLA")


def _url(world: World, number: int, tail: str = "") -> str:
    return f"{world.base}{number}/{tail}"


# ---------------------------------------------------------------------------
# Create, read, numbering
# ---------------------------------------------------------------------------


async def test_create_numbers_per_project_and_records_the_person(client: AsyncClient, world: World) -> None:
    first = await record(
        client,
        world,
        rationale="It is what we run already.",
        decided_on="2026-12-01",
        deciders=[{"login": world.user("recorder").login}, {"name": "Nok Sriwan"}],
        source=world.ref("open"),
    )
    second = await record(client, world, title="Keep one region")
    assert first["ref"] == f"decision:{world.project.key}/1"
    assert second["number"] == 2
    assert first["status"] == "accepted"
    assert first["needs_implementation"] is True
    assert first["deciders"] == [
        {
            "login": world.user("recorder").login,
            "display_name": world.user("recorder").display_name,
            "name": None,
            "hidden": False,
        },
        {"login": None, "display_name": None, "name": "Nok Sriwan", "hidden": False},
    ]
    assert first["source"]["type"] == "issue"
    assert first["source"]["ref"] == world.ref("open")
    assert first["source"]["title"] == "Pick the database"
    # A person's own key: an agent act through that key, by that person.
    assert first["provenance"]["origin"] == "agent"
    assert first["recorded_by"] == world.user("recorder").login
    assert first["autonomous"] is False


async def test_a_browser_session_records_the_person(client: AsyncClient, world: World) -> None:
    from tests.integration.test_link_provenance_api import _use_browser

    await _use_browser(client, world.user("recorder"))
    resp = await client.post(world.base, json={"title": TITLE, "statement": "x"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["provenance"]["origin"] == "person"
    assert body["recorded"] == world.user("recorder").login
    assert body["agent"] is None


async def test_a_deleted_number_is_not_given_again(client: AsyncClient, world: World) -> None:
    await record(client, world)
    second = await record(client, world, title="Second")
    resp = await call(client, world, "recorder", "DELETE", _url(world, second["number"]))
    assert resp.status_code == 204
    third = await record(client, world, title="Third")
    assert third["number"] == 3
    resp = await call(client, world, "recorder", "GET", _url(world, 2))
    assert resp.status_code == 404
    assert resp.json()["errors"][0]["message"] == "Decision not found"


async def test_comment_and_page_sources(client: AsyncClient, world: World) -> None:
    by_comment = await record(client, world, source=f"{world.ref('open')}#1")
    by_page = await record(client, world, source=world.page_ref)
    assert by_comment["source"]["type"] == "comment"
    assert by_comment["source"]["ref"] == f"{world.ref('open')}#1"
    assert "#journal-" in by_comment["source"]["url"]
    assert by_page["source"] == {
        "type": "wiki_page",
        "ref": world.page_ref,
        "title": "Design notes",
        "url": by_page["source"]["url"],
        "passage_number": None,
        "start_ms": None,
        "at": None,
        "excerpt_id": None,
        "parts": None,
    }


@pytest.mark.parametrize(
    "source",
    ["DLA-2", "DLA-2#1", "DLA-1#2", "DLA-1#9", "DLA-99", "wiki:DLA/missing", "DLAH-1", "NOPE-1"],
)
async def test_a_source_you_may_not_open_answers_like_a_missing_one(
    client: AsyncClient, world: World, source: str
) -> None:
    resp = await call(
        client, world, "recorder", "POST", world.base, json={"title": TITLE, "statement": "x", "source": source}
    )
    expected_status = 404 if source.startswith("DLA-1#") else 422
    assert resp.status_code == expected_status, resp.text
    error = resp.json()["errors"][0]
    assert error["code"] == "source_not_found"
    assert error["message"] == "Source not found"


async def test_hidden_sources_leave_no_trace_for_a_reader(client: AsyncClient, world: World) -> None:
    private_issue = await record(client, world, "manager", source=world.ref("secret"))
    private_note = await record(client, world, "manager", source=f"{world.ref('open')}#2")
    assert private_issue["source"]["title"] == "Secret vendor terms"
    assert private_note["source"]["ref"] == f"{world.ref('open')}#2"
    for number in (private_issue["number"], private_note["number"]):
        resp = await call(client, world, "recorder", "GET", _url(world, number))
        assert resp.status_code == 200
        assert resp.json()["source"] is None
        assert "Secret vendor" not in resp.text
        assert world.ref("secret") not in resp.text
        assert f"{world.ref('open')}#2" not in resp.text


async def test_a_wiki_reader_sees_the_published_decision_without_its_private_note(client, world):
    source = f"{world.ref('open')}#2"
    published = await record(client, world, "manager", source=source, statement="Publish the agreed schedule.")

    response = await call(client, world, "wiki_reader", "GET", _url(world, published["number"]))

    assert response.status_code == 200
    assert response.json()["statement"] == "Publish the agreed schedule."
    assert response.json()["source"] is None
    assert source not in response.text and "Vendor price" not in response.text


# ---------------------------------------------------------------------------
# Update, conflicts, delete
# ---------------------------------------------------------------------------


async def test_update_changes_sent_fields_and_refuses_a_stale_lock_version(client: AsyncClient, world: World) -> None:
    created = await record(client, world, rationale="Old reason", decided_on="2026-12-01", source=world.ref("open"))
    resp = await call(
        client,
        world,
        "recorder",
        "PATCH",
        _url(world, 1),
        json={"lock_version": created["lock_version"], "title": "Use PostgreSQL 19", "rationale": None, "source": None},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["title"] == "Use PostgreSQL 19"
    assert body["rationale"] is None
    assert body["source"] is None
    assert body["decided_on"] == "2026-12-01"
    assert body["lock_version"] == created["lock_version"] + 1
    stale = await call(
        client, world, "recorder", "PATCH", _url(world, 1), json={"lock_version": created["lock_version"], "title": "x"}
    )
    assert stale.status_code == 409
    assert stale.json()["errors"][0]["code"] == "conflict_lock_version"


async def test_superseded_cannot_be_set_by_update_or_create(client: AsyncClient, world: World) -> None:
    created = await record(client, world)
    resp = await call(
        client,
        world,
        "recorder",
        "PATCH",
        _url(world, 1),
        json={"lock_version": created["lock_version"], "status": "superseded"},
    )
    assert resp.status_code == 422
    resp = await call(
        client, world, "recorder", "POST", world.base, json={"title": TITLE, "statement": "x", "status": "superseded"}
    )
    assert resp.status_code == 422


async def test_update_requires_lock_version_and_refuses_clearing_the_title(client: AsyncClient, world: World) -> None:
    created = await record(client, world)
    assert (await call(client, world, "recorder", "PATCH", _url(world, 1), json={"title": "x"})).status_code == 422
    resp = await call(
        client,
        world,
        "recorder",
        "PATCH",
        _url(world, 1),
        json={"lock_version": created["lock_version"], "title": None},
    )
    assert resp.status_code == 422


async def test_unknown_decider_login_is_refused(client: AsyncClient, world: World) -> None:
    for login in ("nobody_here", "DLA_NOBODY"):
        resp = await call(
            client,
            world,
            "recorder",
            "POST",
            world.base,
            json={"title": TITLE, "statement": "x", "deciders": [{"login": login}]},
        )
        assert resp.status_code == 422, login
        assert resp.json()["errors"][0]["field"] == "deciders"


# ---------------------------------------------------------------------------
# Supersede
# ---------------------------------------------------------------------------


async def test_supersede_chain_and_cycles(client: AsyncClient, world: World) -> None:
    for title in ("One", "Two", "Three"):
        await record(client, world, title=title)
    resp = await call(client, world, "recorder", "POST", _url(world, 1, "supersede/"), json={"by": 2})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "superseded"
    assert resp.json()["superseded_by"] == 2
    resp = await call(client, world, "recorder", "POST", _url(world, 2, "supersede/"), json={"by": 3})
    assert resp.status_code == 200
    two = (await call(client, world, "recorder", "GET", _url(world, 2))).json()
    assert two["supersedes"] == [1]
    assert two["superseded_by"] == 3
    three = (await call(client, world, "recorder", "GET", _url(world, 3))).json()
    assert three["supersedes"] == [2]
    for old, by in ((3, 1), (3, 2), (2, 1)):
        resp = await call(client, world, "recorder", "POST", _url(world, old, "supersede/"), json={"by": by})
        assert resp.status_code == 422, (old, by)
        assert resp.json()["errors"][0]["code"] == "supersede_cycle"
    resp = await call(client, world, "recorder", "POST", _url(world, 3, "supersede/"), json={"by": 3})
    assert resp.json()["errors"][0]["code"] == "supersede_self"
    resp = await call(client, world, "recorder", "POST", _url(world, 3, "supersede/"), json={"by": 99})
    assert resp.status_code == 422


async def test_supersede_checks_a_given_lock_version(client: AsyncClient, world: World) -> None:
    first = await record(client, world)
    await record(client, world, title="Two")
    resp = await call(
        client,
        world,
        "recorder",
        "POST",
        _url(world, 1, "supersede/"),
        json={"by": 2, "lock_version": first["lock_version"] + 5},
    )
    assert resp.status_code == 409


async def test_deleting_the_superseding_decision_leaves_the_old_one_superseded(
    client: AsyncClient, world: World
) -> None:
    await record(client, world)
    await record(client, world, title="Two")
    await call(client, world, "recorder", "POST", _url(world, 1, "supersede/"), json={"by": 2})
    assert (await call(client, world, "recorder", "DELETE", _url(world, 2))).status_code == 204
    one = (await call(client, world, "recorder", "GET", _url(world, 1))).json()
    assert one["status"] == "superseded"
    assert one["superseded_by"] is None


async def test_reopening_a_superseded_decision_clears_superseded_by(client: AsyncClient, world: World) -> None:
    await record(client, world)
    await record(client, world, title="Two")
    old = (await call(client, world, "recorder", "POST", _url(world, 1, "supersede/"), json={"by": 2})).json()
    resp = await call(
        client,
        world,
        "recorder",
        "PATCH",
        _url(world, 1),
        json={"lock_version": old["lock_version"], "status": "accepted"},
    )
    assert resp.json()["superseded_by"] is None
    assert (await call(client, world, "recorder", "GET", _url(world, 2))).json()["supersedes"] == []


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


async def test_links_by_type(client: AsyncClient, world: World) -> None:
    await record(client, world)
    links = _url(world, 1, "links/")
    implemented = await call(
        client, world, "recorder", "POST", links, json={"link_type": "implemented_by", "target": world.ref("open")}
    )
    assert implemented.status_code == 201, implemented.text
    assert implemented.json()["target"] == world.ref("open")
    assert implemented.json()["provenance"]["origin"] == "agent"
    documented = await call(
        client, world, "recorder", "POST", links, json={"link_type": "documented_in", "target": world.page_ref}
    )
    assert documented.status_code == 201
    relates = await call(
        client, world, "recorder", "POST", links, json={"link_type": "relates", "target": world.page_ref}
    )
    assert relates.status_code == 201
    for link_type, target in (("implemented_by", world.page_ref), ("documented_in", world.ref("open"))):
        resp = await call(client, world, "recorder", "POST", links, json={"link_type": link_type, "target": target})
        assert resp.status_code == 422
        assert resp.json()["errors"][0]["code"] == "link_target_type"
    again = await call(
        client, world, "recorder", "POST", links, json={"link_type": "implemented_by", "target": world.ref("open")}
    )
    assert again.json()["errors"][0]["code"] == "link_exists"
    comment = await call(
        client, world, "recorder", "POST", links, json={"link_type": "relates", "target": f"{world.ref('open')}#1"}
    )
    assert comment.status_code == 422
    hidden = await call(
        client, world, "recorder", "POST", links, json={"link_type": "relates", "target": world.ref("secret")}
    )
    assert hidden.json()["errors"][0]["code"] == "target_not_found"
    body = (await call(client, world, "recorder", "GET", _url(world, 1))).json()
    assert [link["link_type"] for link in body["links"]] == ["implemented_by", "documented_in", "relates"]
    gone = await call(client, world, "recorder", "DELETE", _url(world, 1, f"links/{implemented.json()['id']}/"))
    assert gone.status_code == 204
    missing = await call(client, world, "recorder", "DELETE", _url(world, 1, f"links/{implemented.json()['id']}/"))
    assert missing.status_code == 404


async def test_a_link_to_a_hidden_item_is_left_out_and_cannot_be_removed(client: AsyncClient, world: World) -> None:
    await record(client, world)
    resp = await call(
        client,
        world,
        "manager",
        "POST",
        _url(world, 1, "links/"),
        json={"link_type": "implemented_by", "target": world.ref("secret")},
    )
    assert resp.status_code == 201
    body = await call(client, world, "recorder", "GET", _url(world, 1))
    assert body.json()["links"] == []
    assert "Secret vendor" not in body.text
    gone = await call(client, world, "recorder", "DELETE", _url(world, 1, f"links/{resp.json()['id']}/"))
    assert gone.status_code == 404
    assert gone.json()["errors"][0]["message"] == "Link not found"


async def test_deleting_an_issue_drops_its_links_and_empties_the_source(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await record(client, world, source=world.ref("open"))
    await call(
        client,
        world,
        "recorder",
        "POST",
        _url(world, 1, "links/"),
        json={"link_type": "implemented_by", "target": world.ref("open")},
    )
    issue_id = world.issues["open"].id
    await db_session.execute(delete(Issue).where(Issue.id == issue_id))
    await db_session.commit()
    decision = await db_session.scalar(select(Decision).where(Decision.project_id == world.project.id))
    assert decision is not None
    await db_session.refresh(decision)
    assert decision.source_issue_id is None
    links = await db_session.scalar(select(DecisionLink.id).where(DecisionLink.decision_id == decision.id))
    assert links is None


# ---------------------------------------------------------------------------
# Lists and filters
# ---------------------------------------------------------------------------


async def test_list_filters(client: AsyncClient, world: World) -> None:
    await record(client, world, title="Pick Valkey", decided_on="2026-11-01", deciders=[{"name": "Nok Sriwan"}])
    await record(client, world, title="Use PostgreSQL", status="proposed", source=world.ref("open"))
    await record(client, world, title="Drop the cache", status="rejected", statement="No 100% need_for it")
    resp = await call(client, world, "reader", "GET", world.base)
    assert resp.status_code == 200
    assert [d["number"] for d in resp.json()["items"]] == [3, 2, 1]
    assert resp.json()["total_count"] == 3

    async def numbers(**params: object) -> list[int]:
        resp = await call(client, world, "reader", "GET", world.base, params=params)
        assert resp.status_code == 200, resp.text
        return [d["number"] for d in resp.json()["items"]]

    assert await numbers(status="current") == [2, 1]
    assert await numbers(status=["rejected", "proposed"]) == [3, 2]
    assert await numbers(q="valkey") == [1]
    assert await numbers(q="100%") == [3]
    assert await numbers(q="need_") == [3]
    assert await numbers(decider="nok sriwan") == [1]
    assert await numbers(until="2026-11-02") == [1]
    assert await numbers(item=world.ref("open")) == [2]
    assert await numbers(item=world.ref("secret")) == []
    assert await numbers(limit=1, offset=1) == [2]


async def test_item_filter_counts_links_and_comment_sources(client: AsyncClient, world: World) -> None:
    await record(client, world, source=f"{world.ref('open')}#1")
    await record(client, world, title="Two")
    await record(client, world, "manager", title="Three", source=f"{world.ref('open')}#2")
    await call(
        client,
        world,
        "recorder",
        "POST",
        _url(world, 2, "links/"),
        json={"link_type": "relates", "target": world.ref("open")},
    )
    resp = await call(client, world, "recorder", "GET", world.base, params={"item": world.ref("open")})
    assert [d["number"] for d in resp.json()["items"]] == [2, 1]
    resp = await call(client, world, "manager", "GET", world.base, params={"item": world.ref("open")})
    assert [d["number"] for d in resp.json()["items"]] == [3, 2, 1]


# ---------------------------------------------------------------------------
# Access matrix
# ---------------------------------------------------------------------------


async def test_readers_of_issues_or_the_wiki_read_but_do_not_write(client: AsyncClient, world: World) -> None:
    created = await record(client, world)
    for who in ("reader", "wiki_reader", "manager"):
        resp = await call(client, world, who, "GET", _url(world, 1))
        assert resp.status_code == 200, who
    for who in ("reader", "wiki_reader"):
        resp = await call(client, world, who, "POST", world.base, json={"title": "x", "statement": "y"})
        assert resp.status_code == 403, who
        resp = await call(
            client, world, who, "PATCH", _url(world, 1), json={"lock_version": created["lock_version"], "title": "x"}
        )
        assert resp.status_code == 403, who
        assert (await call(client, world, who, "DELETE", _url(world, 1))).status_code == 403


async def test_a_project_you_cannot_read_is_the_same_404_as_a_missing_one(client: AsyncClient, world: World) -> None:
    await record(client, world)
    hidden_base = f"/api/v1/projects/{world.hidden.key}/decisions/"
    resp = await call(client, world, "manager", "POST", hidden_base, json={"title": "Hidden plan", "statement": "x"})
    assert resp.status_code == 201
    unknown = await call(client, world, "recorder", "GET", "/api/v1/projects/ZZQ/decisions/1/")
    for who, path in (
        ("recorder", f"{hidden_base}1/"),
        ("outsider", _url(world, 1)),
        ("scoped", _url(world, 1)),
    ):
        resp = await call(client, world, who, "GET", path)
        assert resp.status_code == 404, who
        key = path.split("/")[4]
        assert resp.json()["errors"][0]["message"] == unknown.json()["errors"][0]["message"].replace("ZZQ", key)
        assert resp.json()["errors"][0]["code"] == unknown.json()["errors"][0]["code"]
        assert TITLE not in resp.text
        assert "Hidden plan" not in resp.text
    for path in (f"{hidden_base}1/", f"{hidden_base}2/"):
        resp = await call(client, world, "recorder", "GET", path)
        assert resp.status_code == 404
    resp = await call(client, world, None, "GET", _url(world, 1))
    assert resp.status_code == 401


async def test_visitors_get_uniform_401_when_their_only_decision_module_is_off(db_session, world):
    db = db_session
    project, admin = world.project, world.user("admin")
    project.is_public = True
    await db.flush()
    await set_anonymous_permissions(db, project, [Permission.VIEW_WIKI], admin)
    await set_anonymous_access_enabled(db, True, admin, confirmed_projects=[project.key])
    visitor = await get_anonymous_user(db)
    assert visitor is not None
    assert (await decision_access.project_for_reader(db, visitor, project.key)).id == project.id

    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == project.id, EnabledModule.name == "wiki"))
    clear_role_cache(db)

    answers = []
    for key in (project.key, "MISSING"):
        with pytest.raises(AnonymousAccessDeniedError) as refusal:
            await decision_access.project_for_reader(db, visitor, key)
        answers.append((refusal.value.status_code, refusal.value.code, refusal.value.message))
    assert answers[0] == answers[1] and answers[0][0] == 401


async def test_decision_reads_and_refs_require_the_persons_read_permission(client, db_session, world):
    decision = await record(client, world)
    agent = "agent_for_reader"
    assert (await call(client, world, agent, "GET", _url(world, decision["number"]))).status_code == 200

    role = await db_session.scalar(select(Role).where(Role.name == f"{world.prefix} Reader"))
    assert role is not None
    role.permissions = []
    await db_session.commit()
    clear_role_cache(db_session)

    refused = await call(client, world, agent, "GET", _url(world, decision["number"]))
    assert refused.status_code == 404 and TITLE not in refused.text
    checked = await call(client, world, agent, "POST", "/api/v1/refs/resolve/", json={"refs": [decision["ref"]]})
    assert checked.status_code == 200 and not checked.json()["items"][0]["visible"]


# ---------------------------------------------------------------------------
# On behalf of, audit
# ---------------------------------------------------------------------------


async def test_an_agent_records_on_behalf_of_its_person(client: AsyncClient, world: World) -> None:
    body = await record(client, world, "agent_for_recorder")
    recorder = world.user("recorder").login
    assert body["provenance"]["origin"] == "agent"
    assert body["on_behalf_of"] == recorder
    assert body["recorded"].endswith(f"on behalf of {recorder}")
    shown = (await call(client, world, "reader", "GET", _url(world, 1))).json()
    assert shown["recorded"].endswith(f"on behalf of {recorder}")


async def test_an_agent_for_a_person_without_the_permission_is_refused(client: AsyncClient, world: World) -> None:
    resp = await call(client, world, "agent_for_reader", "POST", world.base, json={"title": TITLE, "statement": "x"})
    assert resp.status_code == 403
    assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"


async def test_an_autonomous_agent_records_as_itself(client: AsyncClient, world: World) -> None:
    body = await record(client, world, "loner")
    assert body["autonomous"] is True
    assert body["recorded"].endswith("(autonomous)")


async def test_writes_are_audited_without_text(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    created = await record(client, world)
    await record(client, world, title="Two")
    await call(
        client,
        world,
        "recorder",
        "PATCH",
        _url(world, 1),
        json={"lock_version": created["lock_version"], "title": "New"},
    )
    await call(client, world, "recorder", "POST", _url(world, 1, "supersede/"), json={"by": 2})
    await call(client, world, "recorder", "DELETE", _url(world, 2))
    rows = list(
        (
            await db_session.execute(
                select(SecurityAuditLog)
                .where(SecurityAuditLog.user_id == world.user("recorder").id)
                .where(SecurityAuditLog.event_type.like("decision_%"))
                .order_by(SecurityAuditLog.id)
            )
        ).scalars()
    )
    events = [(row.event_type, row.details.get("number")) for row in rows]
    assert events == [
        ("decision_created", 1),
        ("decision_created", 2),
        ("decision_updated", 1),
        ("decision_superseded", 1),
        ("decision_deleted", 2),
    ]
    assert rows[2].details["changed"] == ["title"]
    assert rows[3].details["by"] == 2
    assert all(row.details["source"] == "api" for row in rows)
    assert all(row.project_id == world.project.id for row in rows)
    assert all(TITLE not in str(row.details) and "New" not in str(row.details) for row in rows)


# ---------------------------------------------------------------------------
# Refs
# ---------------------------------------------------------------------------


async def test_decision_refs_resolve_for_readers_only(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await record(client, world)
    ref = f"decision:{world.project.key}/1"
    seen = await resolve_refs(db_session, world.user("wiki_reader"), [ref, f"decision:{world.project.key}/9"])
    assert seen[0].visible is True
    assert seen[0].url == f"/projects/{world.project.key}/decisions/1/"
    assert seen[1].visible is False
    hidden = await resolve_refs(db_session, world.user("outsider"), [ref, "decision:ZZQ/1"])
    assert [r.visible for r in hidden] == [False, False]
    assert hidden[0].error == hidden[1].error


# ---------------------------------------------------------------------------
# Deciders and the user directory
# ---------------------------------------------------------------------------


async def _stranger_decision(client: AsyncClient, world: World, db_session: AsyncSession) -> str:
    """A user only in the hidden project, named as a decider by the manager; ``reader`` sees members only."""
    from specivo.models.member import Member
    from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
    from specivo.services.permission_service import clear_role_cache
    from tests.factories.user import UserFactory
    from tests.integration.meeting_world import join

    stranger = UserFactory.build(login="dla_stranger", display_name="DLA Stranger", status="active")
    db_session.add(stranger)
    await db_session.flush()
    manager_role = await db_session.scalar(select(Role).where(Role.name == "DLA Manager"))
    assert manager_role is not None
    await join(db_session, stranger, world.hidden, manager_role)
    reader_role = await db_session.scalar(select(Role).where(Role.name == "DLA Reader"))
    assert reader_role is not None
    reader_role.users_visibility = USERS_VISIBILITY_MEMBERS
    assert await db_session.scalar(select(Member.id).where(Member.user_id == stranger.id)) is not None
    await db_session.commit()
    clear_role_cache(db_session)
    await record(client, world, "manager", deciders=[{"login": "dla_stranger"}, {"name": "Nok Sriwan"}])
    return "dla_stranger"


async def test_a_decider_hidden_by_the_user_directory_is_shown_without_a_name(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _stranger_decision(client, world, db_session)
    restricted = await call(client, world, "reader", "GET", _url(world, 1))
    assert restricted.json()["deciders"] == [
        {"login": None, "display_name": None, "name": None, "hidden": True},
        {"login": None, "display_name": None, "name": "Nok Sriwan", "hidden": False},
    ]
    assert "dla_stranger" not in restricted.text
    assert "DLA Stranger" not in restricted.text
    # A member whose roles see every user is shown the decider.
    open_dir = await call(client, world, "recorder", "GET", _url(world, 1))
    assert open_dir.json()["deciders"][0]["login"] == "dla_stranger"


async def test_filtering_by_a_hidden_decider_answers_like_an_unknown_login(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    login = await _stranger_decision(client, world, db_session)
    hidden = await call(client, world, "reader", "GET", world.base, params={"decider": login})
    unknown = await call(client, world, "reader", "GET", world.base, params={"decider": "dla_nobody_at_all"})
    assert hidden.status_code == unknown.status_code == 200
    assert hidden.json() == unknown.json() == {**unknown.json(), "total_count": 0, "items": []}
    seen = await call(client, world, "recorder", "GET", world.base, params={"decider": login})
    assert seen.json()["total_count"] == 1
    by_name = await call(client, world, "reader", "GET", world.base, params={"decider": "nok sriwan"})
    assert by_name.json()["total_count"] == 1


async def test_an_anonymous_reader_is_shown_no_people(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.services.decision_service import DecisionFilters, DecisionService
    from specivo.services.decision_views import decisions_out

    await record(client, world, "agent_for_recorder", deciders=[{"login": "dla_recorder"}, {"name": "Nok Sriwan"}])
    anonymous = await get_anonymous_user(db_session)
    assert anonymous is not None
    decision = await db_session.scalar(select(Decision).where(Decision.project_id == world.project.id))
    assert decision is not None
    shown = (await decisions_out(db_session, anonymous, [decision]))[0]
    assert shown.deciders == []
    assert shown.recorded_by is None
    assert shown.on_behalf_of is None
    assert "dla_recorder" not in shown.model_dump_json()
    for decider in ("dla_recorder", "Nok Sriwan"):
        rows, total = await DecisionService().page(
            db_session, anonymous, world.project, DecisionFilters(decider=decider)
        )
        assert (rows, total) == ([], 0)


# ---------------------------------------------------------------------------
# Review follow-ups: deciders on update, pages, link bookkeeping
# ---------------------------------------------------------------------------


async def test_patch_replaces_deciders_drops_duplicates_and_clears(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    created = await record(client, world, deciders=[{"name": "Nok Sriwan"}])
    resp = await call(
        client,
        world,
        "recorder",
        "PATCH",
        _url(world, 1),
        json={
            "lock_version": created["lock_version"],
            "deciders": [{"name": "Somchai P."}, {"name": "somchai p."}, {"login": "dla_reader"}],
            "rationale": "   ",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [(d["name"], d["login"]) for d in body["deciders"]] == [("Somchai P.", None), (None, "dla_reader")]
    assert body["rationale"] is None
    resp = await call(
        client, world, "recorder", "PATCH", _url(world, 1), json={"lock_version": body["lock_version"], "deciders": []}
    )
    assert resp.json()["deciders"] == []
    rows = list(
        (
            await db_session.execute(
                select(SecurityAuditLog)
                .where(SecurityAuditLog.user_id == world.user("recorder").id)
                .where(SecurityAuditLog.event_type == "decision_updated")
                .order_by(SecurityAuditLog.id)
            )
        ).scalars()
    )
    assert [row.details["changed"] for row in rows] == [["deciders"], ["deciders"]]


async def test_blank_rationale_is_none_on_create(client: AsyncClient, world: World) -> None:
    assert (await record(client, world, rationale="  "))["rationale"] is None


async def test_deleting_a_page_drops_its_links_and_empties_the_source(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.models.wiki import WikiPage

    await record(client, world, source=world.page_ref)
    await call(
        client,
        world,
        "recorder",
        "POST",
        _url(world, 1, "links/"),
        json={"link_type": "documented_in", "target": world.page_ref},
    )
    assert world.page is not None
    await db_session.execute(delete(WikiPage).where(WikiPage.id == world.page.id))
    await db_session.commit()
    body = (await call(client, world, "recorder", "GET", _url(world, 1))).json()
    assert body["source"] is None
    assert body["links"] == []
    decision = await db_session.scalar(select(Decision).where(Decision.project_id == world.project.id))
    assert decision is not None
    await db_session.refresh(decision)
    assert decision.source_wiki_page_id is None


async def test_links_move_the_decisions_version(client: AsyncClient, world: World) -> None:
    created = await record(client, world)
    link = await call(
        client,
        world,
        "recorder",
        "POST",
        _url(world, 1, "links/"),
        json={"link_type": "relates", "target": world.ref("open")},
    )
    after_link = (await call(client, world, "recorder", "GET", _url(world, 1))).json()
    assert after_link["lock_version"] == created["lock_version"] + 1
    await call(client, world, "recorder", "DELETE", _url(world, 1, f"links/{link.json()['id']}/"))
    after_unlink = (await call(client, world, "recorder", "GET", _url(world, 1))).json()
    assert after_unlink["lock_version"] == created["lock_version"] + 2


async def test_an_agent_names_only_deciders_its_person_may_see(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.models.member import Member, MemberRole
    from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
    from specivo.services.permission_service import clear_role_cache
    from tests.factories.user import UserFactory
    from tests.integration.meeting_world import join

    stranger = UserFactory.build(login="dla_stranger2", display_name="DLA Stranger", status="active")
    db_session.add(stranger)
    await db_session.flush()
    manager_role = await db_session.scalar(select(Role).where(Role.name == "DLA Manager"))
    assert manager_role is not None
    await join(db_session, stranger, world.hidden, manager_role)
    restricted = Role(
        name="DLA Recorder restricted",
        permissions=["view_issues", "view_wiki", "manage_decisions"],
        builtin=0,
        issues_visibility="default",
        users_visibility=USERS_VISIBILITY_MEMBERS,
    )
    db_session.add(restricted)
    await db_session.flush()
    member_id = await db_session.scalar(
        select(Member.id).where(Member.user_id == world.user("recorder").id, Member.project_id == world.project.id)
    )
    role_row = await db_session.scalar(select(MemberRole).where(MemberRole.member_id == member_id))
    assert role_row is not None
    role_row.role_id = restricted.id
    await db_session.commit()
    clear_role_cache(db_session)
    body = {"title": TITLE, "statement": "x", "deciders": [{"login": "dla_stranger2"}]}
    # The agent itself may see every user; the person it works for may not see this one.
    refused = await call(client, world, "agent_for_recorder", "POST", world.base, json=body)
    assert refused.status_code == 422
    assert refused.json()["errors"][0]["field"] == "deciders"
    assert (await call(client, world, "manager", "POST", world.base, json=body)).status_code == 201


async def test_deleting_a_user_drops_only_their_decider_row(client, db_session, world):
    user = UserFactory.build(login="decision_decider", status="active")
    db_session.add(user)
    await db_session.flush()
    created = await record(client, world, deciders=[{"login": user.login}, {"name": "External reviewer"}])
    assert len(created["deciders"]) == 2

    await db_session.execute(delete(User).where(User.id == user.id))
    await db_session.commit()

    response = await call(client, world, "recorder", "GET", _url(world, created["number"]))
    assert response.status_code == 200
    assert [decider["name"] for decider in response.json()["deciders"]] == ["External reviewer"]


async def test_link_does_not_report_a_deleted_decision_as_a_duplicate(client, db_session, world, monkeypatch):
    created = await record(client, world)
    decision = await db_session.scalar(
        select(Decision).where(Decision.project_id == world.project.id, Decision.number == created["number"])
    )
    assert decision is not None
    decision_id = decision.id
    resolve = decision_relations.resolve_target

    async def resolve_after_delete(session, actor, ref):
        target = await resolve(session, actor, ref)
        await session.execute(
            delete(Decision).where(Decision.id == decision_id).execution_options(synchronize_session=False)
        )
        return target

    monkeypatch.setattr(decision_relations, "resolve_target", resolve_after_delete)
    with pytest.raises(IntegrityError) as failure:
        await decision_relations.link(
            db_session, world.project, decision, "implemented_by", world.ref("open"), world.user("recorder")
        )
    assert getattr(failure.value.orig, "sqlstate", None) == "23503"
