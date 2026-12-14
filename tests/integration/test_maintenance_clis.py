"""The maintenance commands run as a job of their own: a fresh id per run, like a worker's task id.

Two command-line runs must never pass for the same run (``maintenance_jobs``
checks the run's task id before every write).
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from specivo.core.config import get_settings

# Instance-wide advisory locks, which other tests take too: run alone.
pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def engine():
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


async def test_each_link_rebuild_command_runs_under_its_own_id(engine, monkeypatch):
    from specivo.cli import rebuild_links
    from specivo.services import link_graph_admin_service

    ids: list[str] = []

    async def run(_factory, _project_id, **kwargs):
        ids.append(kwargs["task_id"])
        return {
            "errors": [],
            "sources": 0,
            "rebuilt": 0,
            "skipped": 0,
            "resumed": False,
            "failed": 0,
            "edges": 0,
            "unresolved": 0,
            "duration_seconds": 0.0,
        }

    monkeypatch.setattr(link_graph_admin_service, "run_full_rebuild", run)
    factory = async_sessionmaker(engine)
    for _ in range(2):
        assert await rebuild_links._rebuild(engine, factory, None, restart=False, force=False) == 0
    assert len(set(ids)) == 2 and all(i.startswith("cli-") for i in ids)


async def test_each_fts_reindex_command_runs_under_its_own_id(engine, monkeypatch):
    from specivo.cli import reindex_fts
    from specivo.services import search_reindex_service

    ids: list[str] = []

    async def run(_session, **kwargs):
        ids.append(kwargs["task_id"])
        return {"total": 0}

    monkeypatch.setattr(search_reindex_service, "reindex_fts", run)
    factory = async_sessionmaker(engine)
    for _ in range(2):
        assert await reindex_fts._reindex_with(engine, factory, None, False) == 0
    assert len(set(ids)) == 2 and all(i.startswith("cli-") for i in ids)
