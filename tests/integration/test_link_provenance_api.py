"""Provenance of relations made over REST: browser session, a person's key, a service account's key.

Origin, creator, key, agent session and "on behalf of" come only from how the
request authenticated. Nothing in the body or the headers sets them, for a
non-admin caller as for anyone. A request does not inherit the principal of
the one before it. A service account is refused, with 403
``on_behalf_of_not_permitted``, a relation the person it works for could not
make, and the answer does not name the hidden issue.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.api_key_service import ApiKeyService
from specivo.services.relation_service import RelationService
from tests.factories.user import TEST_PASSWORD, ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_RELATING = ["view_issues", "manage_issue_relations", "edit_issues"]


@dataclass
class Cast:
    world: World
    alex: User
    priya: User
    bot: User  # works for Alex
    loner: User  # works for nobody
    a: Issue
    b: Issue
    c: Issue
    secret: Issue  # private, assigned to the bot


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    world = await build_world(db_session, "LPA")
    alex = UserFactory.build(login="lpa_alex", status="active")
    priya = UserFactory.build(login="lpa_priya", status="active")
    db_session.add_all([alex, priya])
    await db_session.flush()
    bot = ServiceAccountFactory.build(login="lpa_bot", status="active", works_for_id=alex.id)
    loner = ServiceAccountFactory.build(login="lpa_loner", status="active")
    db_session.add_all([bot, loner])
    await db_session.commit()
    for user in (alex, bot, loner):
        await grant(db_session, user, world.home, _RELATING)
    await grant(db_session, priya, world.home, ["view_issues", "manage_issue_relations"])
    a, b, c = [await issue(db_session, world, world.home, name) for name in ("Anchor", "Buoy", "Chart")]
    secret = await issue(db_session, world, world.home, "Quiet harbour plan", private=True)
    secret.assigned_to_id = bot.id
    await db_session.commit()
    return Cast(world, alex, priya, bot, loner, a, b, c, secret)


async def _use_key(client: AsyncClient, db: AsyncSession, user: User) -> int:
    key, raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    await db.commit()
    client.cookies.clear()
    client.headers["Authorization"] = f"Bearer {raw}"
    return key.id


async def _use_browser(client: AsyncClient, user: User) -> None:
    """Sign in as the browser does: the session cookie, and the CSRF cookie echoed as a header on writes."""
    client.headers.pop("Authorization", None)
    resp = await client.get("/api/v1/health/")
    csrf = _cookie(resp, "csrf_token")
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    # Set by hand: the cookies are Secure, which the test transport's plain http would drop.
    client.cookies.set("access_token", _cookie(resp, "access_token"))
    client.cookies.set("csrf_token", csrf)
    client.headers["X-CSRF-Token"] = csrf


def _cookie(resp, name: str) -> str:
    return next(
        value.split("=", 1)[1].split(";")[0]
        for header, value in resp.headers.multi_items()
        if header.lower() == "set-cookie" and value.startswith(f"{name}=")
    )


async def _relate(client: AsyncClient, source: Issue, target: Issue, **extra) -> dict:
    resp = await client.post(
        f"/api/v1/issues/{source.display_key}/relations/",
        json={"issue_to_key": target.display_key, "relation_type": "relates", **extra},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _stored(db: AsyncSession, relation_id: int) -> IssueRelation:
    """The relation as stored now (the request wrote it through its own session object)."""
    stmt = select(IssueRelation).where(IssueRelation.id == relation_id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


async def test_a_browser_session_records_the_person(client, db_session, cast):
    await _use_browser(client, cast.alex)
    relation = await _stored(db_session, (await _relate(client, cast.a, cast.b))["id"])
    assert (relation.origin, relation.created_by_id, relation.created_via_api_key_id) == ("person", cast.alex.id, None)
    assert (relation.created_agent_session_id, relation.created_on_behalf_of_id) == (None, None)


async def test_the_signed_in_person_is_dropped_with_the_request(client, db_session, cast):
    """After the request, the same person writing outside it (a task, a command) is not taken for signed in."""
    await _use_browser(client, cast.alex)
    await _relate(client, cast.a, cast.b)
    relation = await RelationService().create(db_session, cast.a, cast.c, "relates", actor=cast.alex)
    assert (relation.origin, relation.created_by_id) == ("unknown", None)


async def test_a_person_s_key_records_the_agent_the_key_and_the_person(client, db_session, cast):
    key_id = await _use_key(client, db_session, cast.alex)
    relation = await _stored(db_session, (await _relate(client, cast.a, cast.b))["id"])
    assert (relation.origin, relation.created_by_id, relation.created_via_api_key_id) == ("agent", cast.alex.id, key_id)
    assert relation.created_on_behalf_of_id == cast.alex.id
    assert relation.created_agent_session_id is not None
    journals = (await db_session.execute(select(Journal).where(Journal.issue_id.in_([cast.a.id, cast.b.id])))).scalars()
    assert {(j.api_key_id, j.on_behalf_of_id) for j in journals} == {(key_id, cast.alex.id)}


async def test_a_service_account_records_whom_it_works_for(client, db_session, cast):
    key_id = await _use_key(client, db_session, cast.bot)
    relation = await _stored(db_session, (await _relate(client, cast.a, cast.b))["id"])
    assert (relation.origin, relation.created_by_id, relation.created_via_api_key_id) == ("agent", cast.bot.id, key_id)
    assert (relation.created_on_behalf_of_id, relation.created_autonomous) == (cast.alex.id, False)


async def test_no_body_field_or_header_sets_provenance(client, db_session, cast):
    await _use_key(client, db_session, cast.loner)
    client.headers.update({"X-On-Behalf-Of": str(cast.priya.id), "X-Origin": "person"})
    forged = {
        "origin": "import",
        "origin_detail": "forged",
        "created_by_id": cast.priya.id,
        "created_via_api_key_id": None,
        "created_on_behalf_of_id": cast.priya.id,
        "created_autonomous": False,
        "on_behalf_of_id": cast.priya.id,
        "confirmed_by_id": cast.priya.id,
    }
    resp = await client.post(
        f"/api/v1/issues/{cast.a.display_key}/relations/",
        json={"issue_to_key": cast.b.display_key, "relation_type": "relates", **forged},
    )
    assert resp.status_code in (201, 422), resp.text
    if resp.status_code == 422:
        return  # refused outright: nothing forged was stored
    relation = await _stored(db_session, resp.json()["id"])
    assert (relation.origin, relation.origin_detail, relation.created_by_id) == ("agent", None, cast.loner.id)
    assert (relation.created_on_behalf_of_id, relation.created_autonomous, relation.confirmed_by_id) == (
        None,
        True,
        None,
    )


async def test_a_request_does_not_inherit_the_principal_of_the_one_before(client, db_session, cast):
    await _use_key(client, db_session, cast.alex)
    await _relate(client, cast.a, cast.b)
    assert acting_principal.current() is None

    await _use_browser(client, cast.priya)
    relation = await _stored(db_session, (await _relate(client, cast.b, cast.c))["id"])
    assert (relation.origin, relation.created_by_id, relation.created_via_api_key_id) == (
        "person",
        cast.priya.id,
        None,
    )
    assert relation.created_on_behalf_of_id is None


async def test_a_service_account_is_refused_what_its_person_may_not_do(client, db_session, cast):
    secret_key, secret_subject = cast.secret.display_key, cast.secret.subject
    await _use_key(client, db_session, cast.bot)
    resp = await client.post(
        f"/api/v1/issues/{cast.a.display_key}/relations/",
        json={"issue_to_key": secret_key, "relation_type": "relates"},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    assert secret_key not in resp.text and secret_subject not in resp.text
    assert (await db_session.execute(select(IssueRelation))).scalars().all() == []
