"""The full-text reindex commits batch by batch and resumes, unless a search language changed or a restart is asked."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.services import maintenance_jobs
from specivo.services.search_reindex_service import reindex_fts
from tests.integration.link_graph_helpers import World, build_world, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "FRR")


async def _issues(db: AsyncSession, world: World) -> list[Issue]:
    return [await issue(db, world, world.home, f"Pump station {n}", "Check the valves.") for n in range(3)]


def _stop_on(call: int):
    reports: list[dict[str, int]] = []

    def progress(counts: dict[str, int]) -> None:
        reports.append(counts)
        if len(reports) == call:
            raise RuntimeError("worker lost")

    return progress, reports


async def _job(db: AsyncSession, project_id: int) -> dict:
    row = await maintenance_jobs.describe(db, maintenance_jobs.JOB_FTS_REINDEX, f"project:{project_id}")
    assert row is not None
    return row


async def test_a_failure_keeps_the_committed_batches_and_a_rerun_resumes(db_session, world):
    first, second, _third = await _issues(db_session, world)
    progress, reports = _stop_on(2)

    with pytest.raises(RuntimeError, match="worker lost"):
        await reindex_fts(db_session, project_id=world.home.id, batch_size=1, progress_cb=progress)

    assert [r["issues"] for r in reports] == [1, 2]
    job = await _job(db_session, world.home.id)
    assert (job["state"], job["processed"], job["cursor"]) == ("failed", 2, {"target": "issues", "last_id": second.id})
    assert job["error"] == "RuntimeError" and job["stats"]["issues"] == 2

    seen: list[dict[str, int]] = []
    counts = await reindex_fts(db_session, project_id=world.home.id, batch_size=1, progress_cb=seen.append)
    # Only the third issue was left; the counts carry on from the first run.
    assert seen[0]["issues"] == 3
    assert counts["issues"] == 3 and counts["total"] == sum(v for k, v in counts.items() if k != "total")
    job = await _job(db_session, world.home.id)
    assert (job["state"], job["attempts"], job["error"]) == ("done", 2, None)
    assert first.id < second.id


async def test_progress_carries_the_expected_total(db_session, world):
    await _issues(db_session, world)
    seen: list[dict[str, int]] = []
    counts = await reindex_fts(db_session, project_id=world.home.id, batch_size=2, progress_cb=seen.append)
    # A project run counts its rows at the start: the estimate is exact.
    assert all(report["estimated_total"] == counts["total"] for report in seen)
    assert [report["total"] for report in seen][-1] == counts["total"]
    job = await _job(db_session, world.home.id)
    assert (job["total"], job["total_is_estimate"], job["processed"]) == (counts["total"], False, counts["total"])


async def test_a_language_change_starts_over(db_session, world):
    await _issues(db_session, world)
    progress, _reports = _stop_on(1)
    with pytest.raises(RuntimeError):
        await reindex_fts(db_session, project_id=world.home.id, batch_size=1, progress_cb=progress)

    world.home.fts_language = "simple"
    db_session.add(world.home)
    await db_session.commit()

    counts = await reindex_fts(db_session, project_id=world.home.id, batch_size=1)
    assert counts["issues"] == 3  # all three again, not two more
    assert (await _job(db_session, world.home.id))["attempts"] == 1


async def test_restart_starts_over(db_session, world):
    await _issues(db_session, world)
    progress, _reports = _stop_on(2)
    with pytest.raises(RuntimeError):
        await reindex_fts(db_session, project_id=world.home.id, batch_size=1, progress_cb=progress)

    counts = await reindex_fts(db_session, project_id=world.home.id, batch_size=1, restart=True)
    assert counts["issues"] == 3
    assert (await _job(db_session, world.home.id))["attempts"] == 1


async def test_the_status_payload_carries_the_job(admin_client, db_session, world):
    await _issues(db_session, world)
    await reindex_fts(db_session, project_id=world.home.id)
    resp = await admin_client.get(f"/api/v1/projects/{world.home.key}/search/reindex/status/")
    assert resp.status_code == 200, resp.text
    job = resp.json()["job"]
    assert (job["job"], job["state"], job["percent"]) == ("fts_reindex", "done", 100.0)


@pytest.mark.parametrize(("prints", "cleared"), [(["same", "same"], True), (["before", "after"], False)])
async def test_a_language_change_during_the_run_leaves_the_reindex_needed(monkeypatch, prints, cleared):
    """Rows done before the change were tokenised in the old language: the scope still needs a reindex."""
    from specivo.services import search_reindex_service as service
    from specivo.services.settings_service import SettingsService
    from specivo.tasks import search as tasks

    answers = iter(prints)

    async def fingerprint(_session, _project_id):
        return next(answers)

    async def reindex(_session, **_kwargs):
        return {"total": 0}

    written: list[dict] = []

    async def set_many(_self, _session, updates):
        written.append(dict(updates))

    monkeypatch.setattr(service, "language_fingerprint", fingerprint)
    monkeypatch.setattr(service, "reindex_fts", reindex)
    monkeypatch.setattr(SettingsService, "set_many", set_many)
    summary = await tasks._reindex_async(987_201, lambda counts: None)

    assert summary["status"] == "success"
    [updates] = written
    assert (tasks.reindex_needed_key(987_201) in updates) is cleared
