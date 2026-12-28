"""Vector store maintenance: the retire task's retries, the daily statistics task, the index build settings.

- ``drop_embedding_model`` retries a busy table (or any failure) after a
  growing delay, marks the job failed on its last try, stops at once when a
  newer retire took the job over, and is acknowledged late; a running retire
  whose task is gone is stale;
- ``analyze_vector_tables`` is on beat's schedule, daily, and registered;
- the index build reads its memory and parallel workers from the settings,
  whose defaults are what builds used before (256MB, no workers), and refuses
  values PostgreSQL would not take;
- the totals of semantic and hybrid search read ``N+`` on the search page and
  in the MCP tool when they are lower bounds.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from celery.schedules import crontab
from pydantic import ValidationError

from specivo.core import vector_partitions
from specivo.core.vector_partitions import VectorStorageBusyError
from specivo.core.vector_settings import VectorIndexSettings
from specivo.services import embedding_model_drop
from specivo.tasks import vector_storage

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Retire task
# ---------------------------------------------------------------------------


def test_the_retry_delay_doubles_up_to_half_an_hour() -> None:
    delays = [embedding_model_drop.retry_delay(n) for n in range(embedding_model_drop.MAX_RETRIES)]
    assert delays[:4] == [30, 60, 120, 240]
    assert max(delays) == embedding_model_drop.MAX_RETRY_SECONDS == 1800
    assert delays == sorted(delays)


def test_the_retire_task_is_acknowledged_late_and_given_back_when_its_worker_dies() -> None:
    task = vector_storage.drop_embedding_model
    assert task.acks_late is True
    assert task.reject_on_worker_lost is True


def _job(state: str, moved_minutes_ago: float | None, *, started_minutes_ago: float = 300) -> dict[str, Any]:
    now = datetime.now(UTC)
    moved = None if moved_minutes_ago is None else (now - timedelta(minutes=moved_minutes_ago)).isoformat()
    return {
        "state": state,
        "last_batch_at": moved,
        "started_at": (now - timedelta(minutes=started_minutes_ago)).isoformat(),
    }


@pytest.mark.parametrize(
    ("job", "task_state", "stale"),
    [
        # Lost: unknown to Celery (or waiting for a retry that never comes), no move for over 45 minutes.
        (_job("running", 50), "PENDING", True),
        (_job("running", 50), "RETRY", True),
        (_job("running", None, started_minutes_ago=50), "PENDING", True),
        # Waiting between tries: at most half an hour apart.
        (_job("running", 20), "RETRY", False),
        (_job("running", None, started_minutes_ago=5), "PENDING", False),
        # Ended, or not running.
        (_job("running", 50), "FAILURE", False),
        (_job("failed", 50), "PENDING", False),
        (None, "PENDING", False),
    ],
)
def test_a_running_retire_is_stale_once_its_task_is_gone_for_longer_than_the_longest_wait(
    job: dict[str, Any] | None, task_state: str, stale: bool
) -> None:
    assert embedding_model_drop.is_stale(job, task_state) is stale


class _Retry(Exception):  # noqa: N818 - stands for celery's Retry
    def __init__(self, countdown: int) -> None:
        self.countdown = countdown


@pytest.fixture
def task(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The retire task with its work, its failure record and ``retry`` replaced; what they saw."""
    seen: dict[str, Any] = {"failed": [], "error": None}

    async def retire(model_id: int, task_id: str | None) -> None:
        if seen["error"] is not None:
            raise seen["error"]

    async def fail(model_id: int, task_id: str | None, exc: BaseException) -> None:
        seen["failed"].append((model_id, type(exc).__name__))

    def retry(*, countdown: int, exc: BaseException) -> _Retry:
        return _Retry(countdown)

    monkeypatch.setattr(vector_storage, "_drop_async", retire)
    monkeypatch.setattr(vector_storage, "_fail_async", fail)
    monkeypatch.setattr(vector_storage.drop_embedding_model, "retry", retry)
    return seen


def _call(retries: int = 0) -> None:
    vector_storage.drop_embedding_model.push_request(id="retire-task", retries=retries)
    try:
        vector_storage.drop_embedding_model.run(7)
    finally:
        vector_storage.drop_embedding_model.pop_request()


def test_a_busy_table_is_retried_after_a_growing_delay(task: dict[str, Any]) -> None:
    task["error"] = VectorStorageBusyError("detaching chunk_embeddings_m7: the tables were busy; try again")
    with pytest.raises(_Retry) as first:
        _call(retries=0)
    with pytest.raises(_Retry) as third:
        _call(retries=2)
    assert (first.value.countdown, third.value.countdown) == (30, 120)
    assert task["failed"] == []


def test_the_last_try_marks_the_job_failed(task: dict[str, Any]) -> None:
    task["error"] = VectorStorageBusyError("busy")
    with pytest.raises(RuntimeError, match="busy"):
        _call(retries=embedding_model_drop.MAX_RETRIES)
    assert task["failed"] == [(7, "VectorStorageBusyError")]


def test_a_retire_taken_over_by_a_newer_one_stops_without_retrying(task: dict[str, Any]) -> None:
    from specivo.services.maintenance_jobs import JobTakenOverError

    task["error"] = JobTakenOverError("taken over")
    _call()
    assert task["failed"] == []


def test_a_finished_retire_neither_retries_nor_fails(task: dict[str, Any]) -> None:
    _call()
    assert task["failed"] == []


# ---------------------------------------------------------------------------
# Daily statistics
# ---------------------------------------------------------------------------


def test_the_vector_tables_are_analyzed_daily_by_a_registered_task() -> None:
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["analyze-vector-tables"]
    assert entry["task"] == "specivo.tasks.vector_storage.analyze_vector_tables"
    assert entry["task"] in celery_app.tasks
    schedule = entry["schedule"]
    assert isinstance(schedule, crontab)
    assert len(schedule.hour) == 1 and len(schedule.minute) == 1
    assert schedule.day_of_week == set(range(7))


def test_the_retire_task_runs_on_the_default_queue() -> None:
    from specivo.tasks import celery_app

    assert "specivo.tasks.vector_storage.drop_embedding_model" in celery_app.tasks
    assert "specivo.tasks.vector_storage.drop_embedding_model" not in celery_app.conf.task_routes


# ---------------------------------------------------------------------------
# Index build settings
# ---------------------------------------------------------------------------


def test_the_build_settings_default_to_what_fits_any_container(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VECTOR_INDEX_BUILD_MEMORY", raising=False)
    monkeypatch.delenv("VECTOR_INDEX_BUILD_PARALLEL_WORKERS", raising=False)
    settings = VectorIndexSettings(_env_file=None)  # type: ignore[call-arg]
    assert (settings.vector_index_build_memory, settings.vector_index_build_parallel_workers) == ("256MB", 0)


@pytest.mark.parametrize("value", ["256MB", "1GB", "65536kB", " 2GB ", "2047GB"])
def test_build_memory_takes_postgres_sizes(value: str) -> None:
    assert VectorIndexSettings(vector_index_build_memory=value).vector_index_build_memory == value.strip()


@pytest.mark.parametrize(
    "value", ["32MB", "1TB", "2048GB", "9999999MB", "256", "256 MB", "lots", "0GB", "256MB; DROP TABLE x"]
)
def test_build_memory_refuses_what_postgres_would_not_take(value: str) -> None:
    with pytest.raises(ValidationError):
        VectorIndexSettings(vector_index_build_memory=value)


@pytest.mark.parametrize("value", [-1, 65])
def test_parallel_workers_are_bounded(value: int) -> None:
    with pytest.raises(ValidationError):
        VectorIndexSettings(vector_index_build_parallel_workers=value)


async def test_an_index_build_uses_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = VectorIndexSettings(vector_index_build_memory="1GB", vector_index_build_parallel_workers=3)
    monkeypatch.setattr(vector_partitions, "get_vector_index_settings", lambda: settings)
    executed: list[tuple[str, dict[str, Any]]] = []

    class _Session:
        async def execute(self, statement: Any, params: dict[str, Any]) -> None:
            executed.append((str(statement), params))

    await vector_partitions._set_index_memory(_Session())  # type: ignore[arg-type]
    [(sql, params)] = executed
    assert "maintenance_work_mem" in sql and "max_parallel_maintenance_workers" in sql
    assert params == {"memory": "1GB", "workers": "3"}


# ---------------------------------------------------------------------------
# Lower-bound totals as shown
# ---------------------------------------------------------------------------


def test_the_search_page_shows_a_lower_bound_total_and_type_counts_with_a_plus() -> None:
    from specivo.services.search_unified import SearchPage
    from specivo.web.pages.search import _count_labels

    bounded = _count_labels("gearbox", "hybrid", SearchPage([], 17, {"issue": 12, "wiki": 5}, True))
    assert bounded == {"total_label": "17+", "count_labels": {"issue": "12+", "wiki": "5+"}}
    exact = _count_labels("gearbox", "hybrid", SearchPage([], 17, {"issue": 12, "wiki": 5}))
    assert exact == {"total_label": "17", "count_labels": {"issue": "12", "wiki": "5"}}


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_the_mcp_tool_shows_a_lower_bound_total_with_a_plus(mode: str) -> None:
    from specivo.mcp.tools.search import _total_label

    assert _total_label(17, mode, True) == "17+"
    assert _total_label(17, mode, False) == "17"
