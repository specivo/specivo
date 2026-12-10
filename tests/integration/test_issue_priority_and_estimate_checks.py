"""A priority must exist and be active, and an estimate must fit its column: 422, never a database error.

REST issue create and update, and a recurring pattern's template. An update
that sends back the issue's own priority is not judged, so an issue keeps a
priority switched off since. The estimates (``estimated_hours``,
``original_estimate``, ``remaining_estimate``, a template's
``template_estimated_hours``) go from 0 to 99999999.99, what ``Numeric(10, 2)``
holds.
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.lookups import IssuePriority, Tracker
from specivo.models.project import EnabledModule, Project
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_MAX = "99999999.99"
_TOO_LARGE = "100000000"
_UNKNOWN = 987_654_321
_ESTIMATES = ["estimated_hours", "original_estimate", "remaining_estimate"]


@pytest_asyncio.fixture
async def lookups(db_session: AsyncSession) -> tuple[Tracker, IssuePriority, IssuePriority]:
    status = StatusFactory.build(name="PEC New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="PEC Task", default_status_id=status.id)
    normal = PriorityFactory.build(name="PEC Normal", is_default=True, position=2)
    retired = PriorityFactory.build(name="PEC Retired", position=3, active=False)
    db_session.add_all([tracker, normal, retired])
    await db_session.commit()
    return tracker, normal, retired


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    proj = ProjectFactory.build(key="PEC", identifier="pec-checks")
    db_session.add(proj)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=proj.id, name="issue_tracking"))
    await db_session.commit()
    return proj


async def _create(client: AsyncClient, project: Project, tracker: Tracker, **fields: Any):
    body = {"project_key": project.key, "tracker_id": tracker.id, "subject": "Check me", **fields}
    return await client.post(f"/api/v1/projects/{project.key}/issues/", json=body)


def _field(resp) -> str:
    return resp.json()["errors"][0]["field"]


# ---------------------------------------------------------------------------
# Priority
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["unknown", "inactive"])
async def test_create_refuses_an_unknown_or_inactive_priority(
    admin_client: AsyncClient, db_session: AsyncSession, project, lookups, which: str
) -> None:
    tracker, _normal, retired = lookups
    priority_id = _UNKNOWN if which == "unknown" else retired.id
    resp = await _create(admin_client, project, tracker, priority_id=priority_id)
    assert resp.status_code == 422, resp.text
    assert _field(resp) == "priority_id"
    assert "priority" in resp.json()["errors"][0]["message"].lower()


async def test_create_takes_an_active_priority_and_the_default_without_one(
    admin_client: AsyncClient, project, lookups
) -> None:
    tracker, normal, _retired = lookups
    resp = await _create(admin_client, project, tracker, priority_id=normal.id)
    assert resp.status_code == 201, resp.text
    resp = await _create(admin_client, project, tracker)
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("which", ["unknown", "inactive"])
async def test_update_refuses_an_unknown_or_inactive_priority(
    admin_client: AsyncClient, project, lookups, which: str
) -> None:
    tracker, normal, retired = lookups
    created = (await _create(admin_client, project, tracker, priority_id=normal.id)).json()
    priority_id = _UNKNOWN if which == "unknown" else retired.id
    resp = await admin_client.patch(
        f"/api/v1/issues/{created['key']}/", json={"priority_id": priority_id, "lock_version": created["lock_version"]}
    )
    assert resp.status_code == 422, resp.text
    assert _field(resp) == "priority_id"


async def test_an_issue_keeps_a_priority_switched_off_since(
    admin_client: AsyncClient, db_session: AsyncSession, project, lookups
) -> None:
    tracker, normal, _retired = lookups
    created = (await _create(admin_client, project, tracker, priority_id=normal.id)).json()
    normal.active = False
    await db_session.commit()
    resp = await admin_client.patch(
        f"/api/v1/issues/{created['key']}/",
        json={"priority_id": normal.id, "subject": "Still here", "lock_version": created["lock_version"]},
    )
    assert resp.status_code == 200, resp.text


def _pattern(project: Project, tracker: Tracker, **fields: Any) -> dict[str, Any]:
    return {
        "name": "PEC daily",
        "template_tracker_id": tracker.id,
        "template_subject": "PEC daily",
        "freq": "daily",
        "dtstart": "2026-12-01T09:00:00+00:00",
        "timezone": "Asia/Bangkok",
        **fields,
    }


@pytest.mark.parametrize("which", ["unknown", "inactive"])
async def test_a_pattern_template_refuses_an_unknown_or_inactive_priority(
    admin_client: AsyncClient, project, lookups, which: str
) -> None:
    tracker, normal, retired = lookups
    url = f"/api/v1/projects/{project.key}/recurring-patterns/"
    priority_id = _UNKNOWN if which == "unknown" else retired.id
    resp = await admin_client.post(url, json=_pattern(project, tracker, template_priority_id=priority_id))
    assert resp.status_code == 422, resp.text
    assert _field(resp) == "template_priority_id"

    created = await admin_client.post(url, json=_pattern(project, tracker, template_priority_id=normal.id))
    assert created.status_code == 201, created.text
    body = created.json()
    resp = await admin_client.patch(
        f"{url}{body['id']}/", json={"template_priority_id": priority_id, "lock_version": body["lock_version"]}
    )
    assert resp.status_code == 422, resp.text
    assert _field(resp) == "template_priority_id"


# ---------------------------------------------------------------------------
# Estimates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", _ESTIMATES)
async def test_an_estimate_larger_than_the_column_is_refused(
    admin_client: AsyncClient, project, lookups, field: str
) -> None:
    tracker, _normal, _retired = lookups
    resp = await _create(admin_client, project, tracker, **{field: _TOO_LARGE})
    assert resp.status_code == 422, resp.text

    created = await _create(admin_client, project, tracker, **{field: _MAX})
    assert created.status_code == 201, created.text
    body = created.json()
    resp = await admin_client.patch(
        f"/api/v1/issues/{body['key']}/", json={field: _TOO_LARGE, "lock_version": body["lock_version"]}
    )
    assert resp.status_code == 422, resp.text
    resp = await admin_client.patch(
        f"/api/v1/issues/{body['key']}/", json={field: -1, "lock_version": body["lock_version"]}
    )
    assert resp.status_code == 422, resp.text


async def test_a_template_estimate_larger_than_the_column_is_refused(
    admin_client: AsyncClient, project, lookups
) -> None:
    tracker, _normal, _retired = lookups
    url = f"/api/v1/projects/{project.key}/recurring-patterns/"
    resp = await admin_client.post(url, json=_pattern(project, tracker, template_estimated_hours=_TOO_LARGE))
    assert resp.status_code == 422, resp.text
    created = await admin_client.post(url, json=_pattern(project, tracker, template_estimated_hours=_MAX))
    assert created.status_code == 201, created.text
    body = created.json()
    resp = await admin_client.patch(
        f"{url}{body['id']}/", json={"template_estimated_hours": _TOO_LARGE, "lock_version": body["lock_version"]}
    )
    assert resp.status_code == 422, resp.text
