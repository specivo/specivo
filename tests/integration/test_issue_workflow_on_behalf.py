"""Workflow rules of an agent acting for a person, over REST (world: ``on_behalf_workflow_world``).

An agent never exceeds the person it acts for, workflow included: a status
change or a field write the person's roles forbid is refused with 403
``on_behalf_of_not_permitted`` (audited, nothing stored), even when the
agent's own roles allow it, and the person's workflow is not shown. An
agent for a person who may, an agent for an administrator, an autonomous
agent and a signed-in person keep today's rules.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from tests.integration.on_behalf_workflow_world import (
    REFUSED,
    WorkflowWorld,
    build_workflow_world,
    refusals,
    stored_seed,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Agents whose person may close the seed and change its version.
ALLOWED = ("for_mona", "for_ada", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> WorkflowWorld:
    return await build_workflow_world(db_session, "OBF")


async def _send(client: AsyncClient, w: WorkflowWorld, who: str, method: str, url: str, body: Any) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    return await client.request(method, f"/api/v1{url}", json=body, headers={"Authorization": f"Bearer {token}"})


async def _patch(client: AsyncClient, db: AsyncSession, w: WorkflowWorld, who: str, **changes: Any) -> Response:
    seed = await stored_seed(db, w)
    return await _send(
        client, w, who, "PATCH", f"/issues/{w.seed_key}/", {**changes, "lock_version": seed.lock_version}
    )


async def _assert_unchanged(db: AsyncSession, w: WorkflowWorld) -> None:
    seed = await stored_seed(db, w)
    assert (seed.status_id, seed.fixed_version_id, seed.estimated_hours) == (w.open.id, w.first.id, 3)


def _refused(resp: Response) -> None:
    assert resp.status_code == 403, resp.text
    error = resp.json()["errors"][0]
    assert error["code"] == REFUSED, resp.text
    assert "allowed_status_ids" not in resp.text


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"status_id": "closed"}, id="transition"),
        pytest.param({"fixed_version_id": "second"}, id="readonly-field"),
        pytest.param({"estimated_hours": None}, id="required-field"),
    ],
)
async def test_a_change_the_persons_workflow_forbids_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, changes: dict[str, Any]
) -> None:
    w = world
    values = {"closed": w.closed.id, "second": w.second.id}
    body = {name: values.get(value, value) if isinstance(value, str) else value for name, value in changes.items()}
    _refused(await _patch(client, db_session, w, "for_rita", **body))
    await _assert_unchanged(db_session, w)
    rows = await refusals(db_session, w.user("for_rita").id)
    assert rows and rows[0].details["reason"] == REFUSED
    assert rows[0].details["on_behalf_of"] == w.user("rita").id
    assert (rows[0].permission, rows[0].project_id) == ("edit_issues", w.project.id)


async def test_a_change_the_persons_workflow_does_not_govern_still_works(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    resp = await _patch(client, db_session, w, "for_rita", subject="Renamed by agent", fixed_version_id=w.first.id)
    assert resp.status_code == 200, resp.text
    assert (await stored_seed(db_session, w)).subject == "Renamed by agent"


@pytest.mark.parametrize("who", ALLOWED)
async def test_an_agent_whose_person_may_closes_and_retargets(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, who: str
) -> None:
    w = world
    resp = await _patch(client, db_session, w, who, status_id=w.closed.id, fixed_version_id=w.second.id)
    assert resp.status_code == 200, resp.text
    seed = await stored_seed(db_session, w)
    assert (seed.status_id, seed.fixed_version_id) == (w.closed.id, w.second.id)
    assert await refusals(db_session, w.user(who).id) == []


async def test_a_signed_in_person_still_gets_the_workflow_error(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    resp = await _patch(client, db_session, w, "rita", status_id=w.closed.id)
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["code"] == "workflow_transition_denied"
    await _assert_unchanged(db_session, w)


async def test_bulk_edit_lists_the_refused_issue_under_failed(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    for updates in ({"status_id": w.closed.id}, {"fixed_version_id": w.second.id}):
        body = {"issue_ids": [w.seed_id], "updates": updates}
        resp = await _send(client, w, "for_rita", "POST", "/issues/bulk-update/", body)
        assert resp.status_code == 200, resp.text
        assert resp.json()["succeeded"] == []
        assert [item["error"]["code"] for item in resp.json()["failed"]] == [REFUSED]
    await _assert_unchanged(db_session, w)
    assert await refusals(db_session, w.user("for_rita").id)


async def test_bulk_edit_works_for_an_agent_whose_person_may(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    body = {"issue_ids": [w.seed_id], "updates": {"status_id": w.closed.id}}
    resp = await _send(client, w, "for_mona", "POST", "/issues/bulk-update/", body)
    assert resp.status_code == 200 and resp.json()["failed"] == [], resp.text
    assert (await stored_seed(db_session, w)).status_id == w.closed.id


async def test_an_administrator_agent_for_a_non_admin_holds_no_admin_rights(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    """The administrator bypass is the person's, not the agent's: an admin account for Rita has none.

    With no membership of its own it cannot even see the issue (404), and its workflow is not bypassed.
    """
    w = world
    for changes in ({"status_id": w.closed.id}, {"fixed_version_id": w.second.id}):
        resp = await _patch(client, db_session, w, "admin_for_rita", **changes)
        assert resp.status_code == 404, resp.text
    await _assert_unchanged(db_session, w)


@pytest.mark.parametrize("who", ["low_for_mona", "low_for_rita"])
async def test_the_agents_own_workflow_refuses_first_with_its_own_error(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, who: str
) -> None:
    """A Reporter agent gets its own 422 whatever its person may do, and nothing is audited for the person."""
    w = world
    resp = await _patch(client, db_session, w, who, status_id=w.closed.id)
    assert resp.status_code == 422, resp.text
    error = resp.json()["errors"][0]
    assert error["code"] == "workflow_transition_denied"
    assert error["details"]["allowed_status_ids"] == []
    await _assert_unchanged(db_session, w)
    assert await refusals(db_session, w.user(who).id) == []
