"""Who started a maintenance run, and the audit row of the request.

- ``maintenance_jobs.start`` records the requester and the run's options on a
  fresh start and on a resume; a run the instance started itself has none;
- the job summaries name the requester's login;
- asking for a link graph rebuild or a full-text reindex passes the requester
  to the task and writes ``maintenance_run_requested``.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import maintenance_jobs as jobs
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_JOB = "mrr_job"


async def _user(db: AsyncSession, login: str, *, admin: bool = False) -> User:
    user = (AdminUserFactory if admin else UserFactory).build(login=login, status="active")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _total() -> tuple[int | None, bool]:
    return 5, False


class TestRequester:
    async def test_a_fresh_run_records_who_asked_and_how(self, db_session):
        person = await _user(db_session, "mrr_person")
        await jobs.start(
            db_session, _JOB, "instance", restart=True, total=_total, requested=jobs.Requested(person.id, force=True)
        )
        await db_session.commit()

        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None
        assert row["requested_by_id"] == person.id
        assert row["requested_by_login"] == "mrr_person"
        assert row["run_options"] == {"restart": True, "force": True}

    async def test_a_resumed_run_records_the_person_who_resumed_it(self, db_session):
        first = await _user(db_session, "mrr_first")
        second = await _user(db_session, "mrr_second")
        run = await jobs.start(db_session, _JOB, "project:1", total=_total, requested=jobs.Requested(first.id))
        await jobs.advance(db_session, run, {"last_id": 3}, 3)
        await jobs.fail(db_session, run, RuntimeError("worker lost"))
        await db_session.commit()

        again = await jobs.start(db_session, _JOB, "project:1", total=_total, requested=jobs.Requested(second.id))
        await db_session.commit()

        assert again.resumed
        row = await jobs.describe(db_session, _JOB, "project:1")
        assert row is not None
        assert (row["requested_by_login"], row["run_options"]) == ("mrr_second", {"restart": False})

    async def test_a_run_the_instance_started_names_nobody(self, db_session):
        person = await _user(db_session, "mrr_earlier")
        await jobs.start(db_session, _JOB, "project:2", total=_total, requested=jobs.Requested(person.id))
        await db_session.commit()
        # The self-starting backfill (or a command-line run) starts over without a requester.
        await jobs.start(db_session, _JOB, "project:2", restart=True, total=_total)
        await db_session.commit()

        listed = [row for row in await jobs.list_jobs(db_session, _JOB) if row["scope"] == "project:2"]
        assert [(row["requested_by_id"], row["requested_by_login"]) for row in listed] == [(None, None)]


async def _login(client: AsyncClient, user: User) -> None:
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"


async def _requested_rows(db: AsyncSession, task_id: str) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        only_own_audit_rows(select(SecurityAuditLog).where(SecurityAuditLog.event_type == "maintenance_run_requested"))
    )
    return [row for row in rows if row.details.get("task_id") == task_id]


class TestDispatchAudit:
    async def test_a_link_rebuild_request_names_the_requester(self, client, db_session, monkeypatch):
        from specivo.tasks.entity_links import rebuild_link_graph_task

        queued: list[dict[str, Any]] = []
        monkeypatch.setattr(
            rebuild_link_graph_task, "apply_async", lambda args=None, kwargs=None, task_id=None: queued.append(kwargs)
        )
        monkeypatch.setattr("specivo.api.v1.link_graph_admin._task_state", lambda task_id: ("PENDING", None))
        admin = await _user(db_session, "mrr_admin", admin=True)
        project = ProjectFactory.build(key="MRRL", name="Rebuild audit")
        db_session.add(project)
        await db_session.commit()
        await _login(client, admin)

        resp = await client.post(f"/api/v1/projects/{project.key}/links/rebuild/", params={"force": "true"})
        assert resp.status_code == 202, resp.text
        task_id = resp.json()["task_id"]

        assert queued == [{"restart": False, "force": True, "requested_by_id": admin.id}]
        rows = await _requested_rows(db_session, task_id)
        assert len(rows) == 1
        assert rows[0].user_id == admin.id
        assert rows[0].project_id == project.id
        assert rows[0].details == {
            "job": "link_rebuild",
            "scope": f"project:{project.id}",
            "task_id": task_id,
            "restart": False,
            "force": True,
        }

    async def test_a_reindex_request_names_the_requester(self, client, db_session, monkeypatch):
        queued: list[dict[str, Any]] = []

        class _FakeTask:
            def apply_async(self, args=None, kwargs=None, task_id=None):
                queued.append(kwargs)

        monkeypatch.setattr("specivo.api.v1.search_admin.reindex_fts_task", _FakeTask())
        admin = await _user(db_session, "mrr_fts_admin", admin=True)
        project = ProjectFactory.build(key="MRRF", name="Reindex audit")
        db_session.add(project)
        await db_session.commit()
        await _login(client, admin)

        resp = await client.post(f"/api/v1/projects/{project.key}/search/reindex/", params={"restart": "true"})
        assert resp.status_code == 202, resp.text
        task_id = resp.json()["task_id"]

        assert queued == [{"restart": True, "requested_by_id": admin.id}]
        rows = await _requested_rows(db_session, task_id)
        assert [(row.user_id, row.details["job"], row.details["restart"]) for row in rows] == [
            (admin.id, "fts_reindex", True)
        ]
        assert "force" not in rows[0].details
