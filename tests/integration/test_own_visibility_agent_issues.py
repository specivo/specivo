"""Issues an agent creates for a person who sees only their own issues (world: ``own_visibility_agent_world``).

An issue a service account creates while working for a person records that
person (``issues.on_behalf_of_id``) and counts as the person's own under the
``own`` issue visibility. So the person sees it, as they see issues they
authored, and their agent may keep working on it: edit, comment, tag and
resolve it. Nobody else gains anything: another ``own`` person, and the agent
working for them, still neither see nor change it.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.journal import Journal
from specivo.models.tag import Tag, TagLink
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from tests.integration.own_visibility_agent_world import REFUSED, World, build_world, stored_issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SUBJECT = "Quarterly invoice reconciliation"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OVA")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, **kwargs: Any) -> Response:
    headers = {"Authorization": f"Bearer {w.keys[who]}"}
    return await client.request(method, f"/api/v1{url}", headers=headers, **kwargs)


async def _create(client: AsyncClient, w: World, who: str, **fields: Any) -> dict[str, Any]:
    body = {"project_key": w.project.key, "tracker_id": w.tracker.id, "subject": SUBJECT, **fields}
    resp = await _send(client, w, who, "POST", f"/projects/{w.project.key}/issues/", json=body)
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


async def _patch(client: AsyncClient, db: AsyncSession, w: World, who: str, issue: dict, **fields: Any) -> Response:
    stored = await stored_issue(db, issue["id"])
    body = {"lock_version": stored.lock_version, **fields}
    return await _send(client, w, who, "PATCH", f"/issues/{issue['key']}/", json=body)


def _refused(resp: Response) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED, resp.text


def _hidden(resp: Response) -> None:
    """Hidden like a missing issue: the agent reads only what its person may."""
    assert resp.status_code == 404, resp.text
    assert resp.json()["errors"][0]["code"] == "not_found", resp.text


async def _tag_names(db: AsyncSession, issue_id: int) -> list[str]:
    stmt = select(Tag.name).join(TagLink, TagLink.tag_id == Tag.id).where(TagLink.issue_id == issue_id)
    return sorted(await db.scalars(stmt))


async def _comments(db: AsyncSession, issue_id: int) -> list[str]:
    stmt = select(Journal.notes).where(Journal.issue_id == issue_id, Journal.notes.is_not(None)).order_by(Journal.id)
    return [n for n in await db.scalars(stmt) if n is not None]


async def _listed_keys(client: AsyncClient, w: World, who: str) -> set[str]:
    resp = await _send(client, w, who, "GET", f"/projects/{w.project.key}/issues/")
    assert resp.status_code == 200, resp.text
    return {item["key"] for item in resp.json()["items"]}


async def _found_ids(client: AsyncClient, w: World, who: str) -> set[int]:
    resp = await _send(client, w, who, "GET", "/search/", params={"q": "reconciliation", "scope": "issues"})
    assert resp.status_code == 200, resp.text
    return {item["id"] for item in resp.json()["items"] if item["result_type"] == "issue"}


# ---------------------------------------------------------------------------
# What the issue records
# ---------------------------------------------------------------------------


async def test_an_issue_an_agent_creates_records_the_person_it_works_for(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await stored_issue(db_session, (await _create(client, w, "for_omar"))["id"])
    assert (issue.author_id, issue.on_behalf_of_id) == (w.user("for_omar").id, w.user("omar").id)


@pytest.mark.parametrize("who", ["omar", "alex", "loner"])
async def test_people_and_autonomous_agents_record_nobody(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    """A person's own key and an agent working for nobody leave the column empty."""
    w = world
    issue = await stored_issue(db_session, (await _create(client, w, who))["id"])
    assert issue.on_behalf_of_id is None


async def test_the_service_records_nobody_without_a_principal(db_session: AsyncSession, world: World) -> None:
    """A write as the account with no API key and no principal (an import, a script) records nobody."""
    w = world
    data = IssueCreate(project_key=w.project.key, tracker_id=w.tracker.id, subject=SUBJECT)
    issue = await IssueService().create(db_session, w.project, data, w.user("for_omar"))
    assert issue.on_behalf_of_id is None


async def test_the_api_output_does_not_carry_the_column(client: AsyncClient, world: World) -> None:
    w = world
    created = await _create(client, w, "for_omar")
    shown = (await _send(client, w, "omar", "GET", f"/issues/{created['key']}/")).json()
    assert "on_behalf_of_id" not in created and "on_behalf_of_id" not in shown


# ---------------------------------------------------------------------------
# The agent keeps working on what it created
# ---------------------------------------------------------------------------


async def test_the_agent_edits_comments_tags_and_resolves_the_issue_it_created(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _create(client, w, "for_omar")

    resp = await _patch(client, db_session, w, "for_omar", issue, subject="Reconciliation for Q3")
    assert resp.status_code == 200, resp.text
    resp = await _send(client, w, "for_omar", "POST", f"/issues/{issue['key']}/journals/", json={"notes": "Started"})
    assert resp.status_code == 201, resp.text
    resp = await _send(client, w, "for_omar", "PUT", f"/issues/{issue['key']}/tags/", json={"names": ["finance"]})
    assert resp.status_code == 200, resp.text
    resp = await _patch(client, db_session, w, "for_omar", issue, status_id=w.done.id)
    assert resp.status_code == 200, resp.text

    stored = await stored_issue(db_session, issue["id"])
    assert (stored.subject, stored.status_id) == ("Reconciliation for Q3", w.done.id)
    assert await _comments(db_session, issue["id"]) == ["Started"]
    assert await _tag_names(db_session, issue["id"]) == ["finance"]


async def test_an_agent_for_another_own_person_finds_no_issue(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``for_nina`` would see the issue by its own role, but ``nina`` does not: it is hidden, nothing changes."""
    w = world
    issue = await _create(client, w, "for_omar")

    _hidden(await _patch(client, db_session, w, "for_nina", issue, subject="Taken over"))
    _hidden(await _send(client, w, "for_nina", "POST", f"/issues/{issue['key']}/journals/", json={"notes": "Mine"}))
    _hidden(await _send(client, w, "for_nina", "PUT", f"/issues/{issue['key']}/tags/", json={"names": ["x"]}))
    _hidden(await _patch(client, db_session, w, "for_nina", issue, status_id=w.done.id))

    stored = await stored_issue(db_session, issue["id"])
    assert (stored.subject, stored.status_id) == (SUBJECT, w.open.id)
    assert await _comments(db_session, issue["id"]) == []
    assert await _tag_names(db_session, issue["id"]) == []


async def test_an_agent_for_an_own_person_finds_no_other_issue(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """An issue ``alex`` created is not ``omar``'s, so it is hidden from his agent too."""
    w = world
    issue = await _create(client, w, "alex")
    _hidden(await _patch(client, db_session, w, "for_omar", issue, subject="Changed"))


# ---------------------------------------------------------------------------
# Who sees it
# ---------------------------------------------------------------------------


async def test_the_person_sees_the_issue_their_agent_created(client: AsyncClient, world: World) -> None:
    w = world
    created = await _create(client, w, "for_omar")
    key = created["key"]
    resp = await _send(client, w, "omar", "GET", f"/issues/{key}/")
    assert resp.status_code == 200, resp.text
    assert key in await _listed_keys(client, w, "omar")
    assert created["id"] in await _found_ids(client, w, "omar")


async def test_another_own_person_does_not_see_it(client: AsyncClient, world: World) -> None:
    w = world
    created = await _create(client, w, "for_omar")
    key = created["key"]
    resp = await _send(client, w, "nina", "GET", f"/issues/{key}/")
    assert resp.status_code == 404, resp.text
    assert key not in await _listed_keys(client, w, "nina")
    assert created["id"] not in await _found_ids(client, w, "nina")
    # Nor does her agent, though its own role would; the agent for omar finds it, so search works at all.
    assert created["id"] not in await _found_ids(client, w, "for_nina")
    assert created["id"] in await _found_ids(client, w, "for_omar")


async def test_the_person_does_not_see_issues_their_agent_did_not_create_for_them(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """An issue ``for_omar`` created while it worked for nobody stays hidden from ``omar``."""
    w = world
    w.user("for_omar").works_for_id = None
    await db_session.commit()
    key = (await _create(client, w, "for_omar"))["key"]
    assert key not in await _listed_keys(client, w, "omar")
    resp = await _send(client, w, "omar", "GET", f"/issues/{key}/")
    assert resp.status_code == 404, resp.text


async def test_the_person_keeps_seeing_it_after_the_agent_works_for_somebody_else(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The person is recorded when the issue is created: reassigning the agent later changes nothing."""
    w = world
    key = (await _create(client, w, "for_omar"))["key"]
    w.user("for_omar").works_for_id = w.user("nina").id
    await db_session.commit()
    assert key in await _listed_keys(client, w, "omar")
    assert key not in await _listed_keys(client, w, "nina")


async def test_a_private_issue_an_agent_created_is_seen_by_its_person_at_default_visibility(
    client: AsyncClient, world: World
) -> None:
    """``alex`` sees every issue but private ones that are not his; one his agent created for him is his."""
    w = world
    key = (await _create(client, w, "for_alex", is_private=True))["key"]
    resp = await _send(client, w, "alex", "GET", f"/issues/{key}/")
    assert resp.status_code == 200, resp.text
    assert key in await _listed_keys(client, w, "alex")
    for other in ("omar", "nina"):
        assert key not in await _listed_keys(client, w, other)

    hidden = (await _create(client, w, "loner", is_private=True))["key"]
    assert hidden not in await _listed_keys(client, w, "alex")
