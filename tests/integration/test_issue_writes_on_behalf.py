"""Issue, comment and wiki writes over REST by an agent acting for a person (world: ``on_behalf_writes_world``).

An agent never exceeds the person it acts for: the services that create,
edit, move and delete issues, add comments and create, edit, rename, move,
delete and restore wiki pages refuse a service account whose person lacks the permission
with 403 ``on_behalf_of_not_permitted``, an audit row, and nothing stored. A project the
person cannot reach at all is hidden from the agent instead (404, audited the same way). An issue the
person cannot see is hidden from their agent as if it were missing (404): reads bind an
agent to its person too. An agent for a member works as before, an autonomous agent
keeps its own rights, and people signed in are not affected.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from specivo.services.wiki_service import WikiService
from tests.integration.on_behalf_rest import audited_permissions, hidden, refused_for
from tests.integration.on_behalf_writes_world import (
    REFUSED,
    World,
    build_world,
    comment_count,
    issue_count,
    page_count,
    refusals,
    stored_issue,
    stored_page,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Agents whose person may not write in ``home``: no access, no permission, cannot see ``seed``.
BARRED = ("for_priya", "for_dana", "for_omar")
#: Agents whose person cannot see ``seed`` (no access, own issues only): it is hidden from them, 404.
UNSEEN = ("for_priya", "for_omar")
#: Agents that keep working: one for a member, one for nobody.
ALLOWED = ("for_alex", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBW")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    headers = {"Authorization": f"Bearer {token}"}
    return await client.request(method, f"/api/v1{url}", json=body, headers=headers)


def _refused(resp: Response, *hidden: str) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED, resp.text
    for text in hidden:
        assert text not in resp.text


def _hidden(resp: Response, *hidden: str) -> None:
    assert resp.status_code == 404, resp.text
    assert resp.json()["errors"][0]["code"] == "not_found", resp.text
    for text in hidden:
        # A missing issue's 404 quotes the key that was asked for; nothing else may name it.
        assert text not in resp.text.replace(f"'{text}'", ""), resp.text


def _stopped(resp: Response, who: str, *hidden: str) -> bool:
    """Hidden (404) for an agent whose person cannot see the issue, else refused (403); True when refused."""
    if who in UNSEEN:
        _hidden(resp, *hidden)
        return False
    _refused(resp, *hidden)
    return True


def _create_body(w: World, project: str, subject: str) -> dict[str, Any]:
    return {"project_key": w.projects[project].key, "tracker_id": w.tracker.id, "subject": subject}


async def _create(client: AsyncClient, w: World, who: str, subject: str = "By agent") -> Response:
    return await _send(client, w, who, "POST", f"/projects/{w.home.key}/issues/", _create_body(w, "home", subject))


async def _update(client: AsyncClient, db: AsyncSession, w: World, who: str, subject: str) -> Response:
    seed = await stored_issue(db, w.seed_id)
    assert seed is not None
    return await _send(
        client, w, who, "PATCH", f"/issues/{w.seed_key}/", {"subject": subject, "lock_version": seed.lock_version}
    )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED[:2])
async def test_create_is_refused_when_the_person_may_not_add_issues(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    before = await issue_count(db_session, w.home)
    refused_for(who, await _create(client, w, who))
    assert await issue_count(db_session, w.home) == before
    rows = await refusals(db_session, w.user(who))
    assert rows and rows[0].details["reason"] == REFUSED
    assert rows[0].details["on_behalf_of"] == w.user(who.removeprefix("for_")).id
    assert rows[0].permission in audited_permissions(who, "add_issues") and rows[0].project_id == w.home.id


@pytest.mark.parametrize("who", ALLOWED)
async def test_create_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _create(client, world, who, f"By {who}")
    assert resp.status_code == 201, resp.text
    issue = await stored_issue(db_session, resp.json()["id"])
    assert issue is not None and issue.project_id == w.home.id and issue.author_id == w.user(who).id


async def test_create_under_a_parent_the_person_cannot_see_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    before = await issue_count(db_session, w.home)
    body = {**_create_body(w, "home", "Child"), "parent_id": w.seed_id}
    _hidden(await _send(client, w, "for_omar", "POST", f"/projects/{w.home.key}/issues/", body), w.seed_key, "Seed")
    assert await issue_count(db_session, w.home) == before


async def test_an_agent_for_a_person_who_sees_only_own_issues_may_create_one(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    resp = await _create(client, world, "for_omar")
    assert resp.status_code == 201, resp.text


# ---------------------------------------------------------------------------
# Update and bulk edit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_update_is_refused_when_the_person_may_not_edit_or_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    refused = _stopped(await _update(client, db_session, w, who, "Changed by agent"), who, w.seed_key, "Seed")
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None and seed.subject == "Seed"
    if refused:
        rows = await refusals(db_session, w.user(who))
        assert rows and rows[0].permission == "edit_issues"


async def test_moving_an_issue_under_a_parent_the_person_cannot_see_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Omar may edit an issue assigned to him, but not put it under ``seed``, which he cannot see."""
    w = world
    body = {**_create_body(w, "home", "Own task"), "assigned_to_id": w.user("omar").id}
    resp = await _send(client, w, "for_omar", "POST", f"/projects/{w.home.key}/issues/", body)
    assert resp.status_code == 201, resp.text
    own_id, own_key = resp.json()["id"], resp.json()["key"]
    own = await stored_issue(db_session, own_id)
    assert own is not None
    body = {"parent_id": w.seed_id, "lock_version": own.lock_version}
    _refused(await _send(client, w, "for_omar", "PATCH", f"/issues/{own_key}/", body), w.seed_key, "Seed")
    own = await stored_issue(db_session, own_id)
    assert own is not None and own.parent_id is None


@pytest.mark.parametrize("who", ALLOWED)
async def test_update_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    resp = await _update(client, db_session, world, who, f"Changed by {who}")
    assert resp.status_code == 200, resp.text
    seed = await stored_issue(db_session, world.seed_id)
    assert seed is not None and seed.subject == f"Changed by {who}"


@pytest.mark.parametrize("who", BARRED)
async def test_bulk_edit_refuses_each_issue_the_person_may_not_edit(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    body = {"issue_ids": [w.seed_id], "updates": {"subject": "Bulk by agent"}}
    resp = await _send(client, w, who, "POST", "/issues/bulk-update/", body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["succeeded"] == []
    code = "not_found" if who in UNSEEN else REFUSED
    assert [item["error"]["code"] for item in resp.json()["failed"]] == [code]
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None and seed.subject == "Seed"


async def test_bulk_edit_works_for_an_agent_of_a_member(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    body = {"issue_ids": [w.seed_id], "updates": {"subject": "Bulk by helper"}}
    resp = await _send(client, w, "for_alex", "POST", "/issues/bulk-update/", body)
    assert resp.status_code == 200 and resp.json()["failed"] == [], resp.text
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None and seed.subject == "Bulk by helper"


# ---------------------------------------------------------------------------
# Move
# ---------------------------------------------------------------------------


async def test_move_out_of_a_project_the_person_cannot_reach_is_hidden(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _send(
        client, w, "for_priya", "POST", f"/issues/{w.seed_key}/move/", {"target_project_key": w.away.key}
    )
    _hidden(resp, w.seed_key, "Seed")
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None and seed.project_id == w.home.id and seed.display_key == w.seed_key


async def test_move_into_a_project_the_person_cannot_reach_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _send(
        client, w, "for_priya", "POST", f"/issues/{w.abroad_key}/move/", {"target_project_key": w.home.key}
    )
    hidden(resp)  # the person cannot reach ``home``: neither does the agent
    abroad = await stored_issue(db_session, w.abroad_id)
    assert abroad is not None and abroad.project_id == w.away.id and abroad.display_key == w.abroad_key
    rows = await refusals(db_session, w.user("for_priya"))
    assert rows and {(r.project_id, r.permission, r.details["reason"]) for r in rows} == {(w.home.id, None, REFUSED)}


@pytest.mark.parametrize("who", ALLOWED)
async def test_move_works_both_ways_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _send(client, w, who, "POST", f"/issues/{w.seed_key}/move/", {"target_project_key": w.away.key})
    assert resp.status_code == 200, resp.text
    resp = await _send(
        client, w, who, "POST", f"/issues/{resp.json()['key']}/move/", {"target_project_key": w.home.key}
    )
    assert resp.status_code == 200, resp.text
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None and seed.project_id == w.home.id


# ---------------------------------------------------------------------------
# Delete and comments
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_delete_is_refused_when_the_person_may_not_delete_or_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    _stopped(await _send(client, w, who, "DELETE", f"/issues/{w.seed_key}/"), who, w.seed_key, "Seed")
    assert await stored_issue(db_session, w.seed_id) is not None


async def test_bulk_delete_hides_an_issue_the_person_cannot_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _send(client, w, "for_priya", "POST", "/issues/bulk-delete/", {"issue_ids": [w.seed_id]})
    assert resp.status_code == 200, resp.text
    assert [item["error"]["code"] for item in resp.json()["failed"]] == ["not_found"]
    assert await stored_issue(db_session, w.seed_id) is not None


@pytest.mark.parametrize("who", ALLOWED)
async def test_delete_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    assert (await _send(client, w, who, "DELETE", f"/issues/{w.seed_key}/")).status_code == 204
    assert await stored_issue(db_session, w.seed_id) is None


@pytest.mark.parametrize("who", BARRED)
async def test_comment_is_refused_when_the_person_may_not_comment_or_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _send(client, w, who, "POST", f"/issues/{w.seed_key}/journals/", {"notes": "Agent note"})
    refused = _stopped(resp, who, w.seed_key, "Seed")
    assert await comment_count(db_session, w.seed_id) == 0
    if refused:
        assert (await refusals(db_session, w.user(who)))[0].permission == "add_issue_notes"


@pytest.mark.parametrize("who", ALLOWED)
async def test_comment_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _send(client, w, who, "POST", f"/issues/{w.seed_key}/journals/", {"notes": "Agent note"})
    assert resp.status_code == 201, resp.text
    assert await comment_count(db_session, w.seed_id) == 1


# ---------------------------------------------------------------------------
# Wiki pages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["for_priya", "for_dana"])
async def test_wiki_writes_are_refused_when_the_person_may_not_make_them(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    pages = await page_count(db_session, w.home)
    base = f"/projects/{w.home.key}/wiki/"
    refused_for(who, await _send(client, w, who, "POST", base, {"title": "Agent page", "text": "Hello"}))
    assert await page_count(db_session, w.home) == pages
    page = await stored_page(db_session, w.page_id)
    body = {"text": "Agent text", "lock_version": page.lock_version}
    refused_for(who, await _send(client, w, who, "PATCH", f"{base}{w.page_slug}/", body))
    refused_for(who, await _send(client, w, who, "DELETE", f"{base}{w.page_slug}/"))
    page = await stored_page(db_session, w.page_id)
    assert page.deleted_at is None and page.lock_version == body["lock_version"]


@pytest.mark.parametrize("who", ALLOWED)
async def test_wiki_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    base = f"/projects/{w.home.key}/wiki/"
    assert (await _send(client, w, who, "POST", base, {"title": f"Page {who}", "text": "Hi"})).status_code == 201
    page = await stored_page(db_session, w.page_id)
    body = {"text": "Agent text", "lock_version": page.lock_version}
    assert (await _send(client, w, who, "PATCH", f"{base}{w.page_slug}/", body)).status_code == 200
    assert (await _send(client, w, who, "DELETE", f"{base}{w.page_slug}/")).status_code == 204


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


async def test_people_signed_in_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Alex may write; Priya, outside ``home``, gets the ordinary refusal, not the agents' one."""
    w = world
    assert (await _create(client, w, "alex", "By Alex")).status_code == 201
    assert (await _update(client, db_session, w, "alex", "Changed by Alex")).status_code == 200
    resp = await _send(client, w, "alex", "POST", f"/issues/{w.seed_key}/move/", {"target_project_key": w.away.key})
    assert resp.status_code == 200, resp.text
    resp = await _create(client, w, "priya")
    assert resp.status_code in (403, 404) and resp.json()["errors"][0]["code"] != REFUSED
    assert await refusals(db_session, w.user("alex")) == []


async def _second_page(db: AsyncSession, w: World, title: str) -> tuple[int, str]:
    page, _content = await WikiService().create_page(db, w.home.id, title, "Other text", w.user("alex"))
    await db.commit()
    return page.id, page.slug


@pytest.mark.parametrize("who", ["for_priya", "for_dana"])
async def test_wiki_rename_move_and_restore_are_refused_when_the_person_may_not_make_them(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    base = f"/projects/{w.home.key}/wiki/"
    _other_id, other_slug = await _second_page(db_session, w, "Shelf")
    page = await stored_page(db_session, w.page_id)
    title, lock = page.title, page.lock_version
    body = {"title": "Renamed by agent", "lock_version": lock}
    refused_for(who, await _send(client, w, who, "POST", f"{base}{w.page_slug}/rename/", body))
    body = {"text": "First text", "lock_version": lock, "parent_slug": other_slug}
    refused_for(who, await _send(client, w, who, "PATCH", f"{base}{w.page_slug}/", body))
    page = await stored_page(db_session, w.page_id)
    assert (page.title, page.parent_id, page.lock_version) == (title, None, lock)

    trashed_id, trashed_slug = await _second_page(db_session, w, "Bin")
    await WikiService().delete_page(db_session, trashed_id, w.user("alex"))
    await db_session.commit()
    refused_for(who, await _send(client, w, who, "POST", f"{base}{trashed_slug}/restore/"))
    assert (await stored_page(db_session, trashed_id)).deleted_at is not None


@pytest.mark.parametrize("who", ALLOWED)
async def test_wiki_rename_move_and_restore_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    base = f"/projects/{w.home.key}/wiki/"
    other_id, other_slug = await _second_page(db_session, w, "Shelf")
    page = await stored_page(db_session, w.page_id)
    body = {"text": "First text", "lock_version": page.lock_version, "parent_slug": other_slug}
    assert (await _send(client, w, who, "PATCH", f"{base}{w.page_slug}/", body)).status_code == 200
    page = await stored_page(db_session, w.page_id)
    assert page.parent_id == other_id
    body = {"title": f"Renamed by {who}", "lock_version": page.lock_version}
    assert (await _send(client, w, who, "POST", f"{base}{w.page_slug}/rename/", body)).status_code == 200
    trashed_id, trashed_slug = await _second_page(db_session, w, "Bin")
    await WikiService().delete_page(db_session, trashed_id, w.user("alex"))
    await db_session.commit()
    assert (await _send(client, w, who, "POST", f"{base}{trashed_slug}/restore/")).status_code == 200
    assert (await stored_page(db_session, trashed_id)).deleted_at is None
