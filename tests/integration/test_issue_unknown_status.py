"""A status id that does not exist is a 422 naming the field, never a database error, and nothing is stored.

REST issue create and update, a recurring pattern's template, and the MCP
create and update tools (serial: the MCP tools share process-global state).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue, specivo_update_issue
from specivo.models.issue import Issue
from specivo.models.lookups import Tracker
from specivo.models.project import EnabledModule, Project
from specivo.services.api_key_service import ApiKeyService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_UNKNOWN = 987_654_321


@pytest_asyncio.fixture
async def tracker(db_session: AsyncSession) -> Tracker:
    status = StatusFactory.build(name="UST New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    made = TrackerFactory.build(name="UST Task", default_status_id=status.id)
    db_session.add_all([made, PriorityFactory.build(name="UST Normal", is_default=True, position=2)])
    await db_session.commit()
    return made


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    proj = ProjectFactory.build(key="UST", identifier="ust-checks")
    db_session.add(proj)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=proj.id, name="issue_tracking"))
    await db_session.commit()
    return proj


async def _create(client: AsyncClient, project: Project, tracker: Tracker, **fields: Any):
    body = {"project_key": project.key, "tracker_id": tracker.id, "subject": "Check the status", **fields}
    return await client.post(f"/api/v1/projects/{project.key}/issues/", json=body)


async def _issues_in(session: AsyncSession, project_id: int) -> int:
    return int(await session.scalar(select(func.count()).select_from(Issue).where(Issue.project_id == project_id)))


async def test_rest_create_refuses_an_unknown_status_and_stores_nothing(
    admin_client: AsyncClient, db_session: AsyncSession, project, tracker, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        resp = await _create(admin_client, project, tracker, status_id=_UNKNOWN)
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "status_id"
    assert await _issues_in(db_session, project.id) == 0
    assert not [r for r in caplog.records if r.exc_info], "no traceback is logged"


async def test_rest_update_refuses_an_unknown_status(admin_client: AsyncClient, project, tracker) -> None:
    created = (await _create(admin_client, project, tracker)).json()
    resp = await admin_client.patch(
        f"/api/v1/issues/{created['key']}/", json={"status_id": _UNKNOWN, "lock_version": created["lock_version"]}
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "status_id"


async def test_a_pattern_template_refuses_an_unknown_status(admin_client: AsyncClient, project, tracker) -> None:
    resp = await admin_client.post(
        f"/api/v1/projects/{project.key}/recurring-patterns/",
        json={
            "name": "UST daily",
            "template_tracker_id": tracker.id,
            "template_subject": "UST daily",
            "template_status_id": _UNKNOWN,
            "freq": "daily",
            "dtstart": "2026-12-01T09:00:00+00:00",
            "timezone": "Asia/Bangkok",
        },
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "template_status_id"


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every MCP tool call on the test's rolled-back session."""

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@pytest_asyncio.fixture
async def mcp_world(db_session: AsyncSession, use_test_session: None):
    world = await build_world(db_session, "USM")
    member = UserFactory.build(login="usm_member", status="active")
    db_session.add(member)
    await db_session.commit()
    await grant(db_session, member, world.home, ["view_issues", "add_issues", "edit_issues"])
    _key, raw = await ApiKeyService().create_key(db_session, user_id=member.id, name="usm-member-key")
    await db_session.commit()
    mcp_raw_key_var.set(raw)
    return world


@pytest.mark.serial
async def test_mcp_create_refuses_an_unknown_status_with_a_validation_error(
    mcp_world, db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    project_id = mcp_world.home.id  # read before the refused call rolls the session back
    with caplog.at_level(logging.WARNING), pytest.raises(ToolError) as refused:
        await specivo_create_issue(
            project_key=mcp_world.home.key, tracker_id=mcp_world.tracker_id, subject="Feed the fish", status_id=_UNKNOWN
        )
    assert "Internal error" not in str(refused.value)
    assert "status" in str(refused.value).lower()
    assert await _issues_in(db_session, project_id) == 0
    assert not [r for r in caplog.records if r.exc_info], "no traceback is logged"


@pytest.mark.serial
async def test_mcp_update_refuses_an_unknown_status_with_a_validation_error(mcp_world) -> None:
    created = await specivo_create_issue(
        project_key=mcp_world.home.key, tracker_id=mcp_world.tracker_id, subject="Clean the tank"
    )
    key = created.split()[2].rstrip(":")
    with pytest.raises(ToolError) as refused:
        await specivo_update_issue(issue_ref=key, status_id=_UNKNOWN)
    assert "Internal error" not in str(refused.value)
    assert "status" in str(refused.value).lower()
