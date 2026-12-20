"""Migration 0170: embedding model states and fingerprint, the drop job's name, no project_embedding_configs.

Seeded at 0167: a default model, a second model, a retire job row and an
interrupted backfill job row. Upgrade makes the default ``active`` (activated
when it was registered) and the other ``retired`` with no ``retired_at`` (so
the grace-period drop never takes it), renames the job row to
``embedding_model_drop``, drops the backfill's ``reembed: false`` (so it still
resumes) and drops ``project_embedding_configs``. Downgrade puts each back.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_NAMES = ("m170-default", "m170-other")


def _alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _execute(sql: str, **params: object) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _cleanup() -> None:
    ids = [row[0] for row in await _execute("SELECT id FROM embedding_models WHERE name = ANY(:n)", n=list(_NAMES))]
    for model_id in ids:
        await _execute("DELETE FROM maintenance_jobs WHERE scope = :s", s=f"model:{model_id}")
    await _execute("DELETE FROM embedding_models WHERE name = ANY(:n)", n=list(_NAMES))


async def test_states_job_names_and_the_dropped_table_upgrade_and_downgrade() -> None:
    _alembic("downgrade", "0167")
    previous_default = await _execute("SELECT id FROM embedding_models WHERE is_default")
    try:
        await _execute("UPDATE embedding_models SET is_default = false")
        await _execute(
            "INSERT INTO embedding_models (name, provider, model_name, dimensions, is_default)"
            " VALUES ('m170-default', 'mock', 'm170-a', 8, true), ('m170-other', 'mock', 'm170-b', 8, false)"
        )
        default_id, other_id = (
            row[0]
            for row in await _execute(
                "SELECT id FROM embedding_models WHERE name = ANY(:n) ORDER BY name", n=list(_NAMES)
            )
        )
        await _execute(
            "INSERT INTO maintenance_jobs (job, scope, state) VALUES ('embedding_model_retire', :s, 'failed')",
            s=f"model:{other_id}",
        )
        await _execute(
            "INSERT INTO maintenance_jobs (job, scope, state, params, cursor)"
            " VALUES ('embedding_backfill', :s, 'failed', '{\"reembed\": false}', '{\"last_id\": 9}')",
            s=f"model:{default_id}",
        )

        _alembic("upgrade", "0170")

        states = await _execute(
            "SELECT name, state, activated_at IS NOT NULL, retired_at, fingerprint FROM embedding_models"
            " WHERE name = ANY(:n) ORDER BY name",
            n=list(_NAMES),
        )
        assert states == [("m170-default", "active", True, None, None), ("m170-other", "retired", False, None, None)]
        jobs = await _execute(
            "SELECT job, params FROM maintenance_jobs WHERE scope = ANY(:s) ORDER BY job",
            s=[f"model:{default_id}", f"model:{other_id}"],
        )
        assert jobs == [("embedding_backfill", {}), ("embedding_model_drop", {})]
        assert await _execute("SELECT to_regclass('project_embedding_configs')") == [(None,)]
        with pytest.raises(Exception, match="ck_embedding_models_default_is_active"):
            await _execute("UPDATE embedding_models SET is_default = true, state = 'retired' WHERE id = :i", i=other_id)

        _alembic("downgrade", "0167")

        assert await _execute("SELECT to_regclass('project_embedding_configs')::text") == [
            ("project_embedding_configs",)
        ]
        columns = await _execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'embedding_models'"
            " AND column_name IN ('state', 'fingerprint', 'activated_at', 'retired_at')"
        )
        assert columns == []
        jobs = await _execute(
            "SELECT job, params FROM maintenance_jobs WHERE scope = ANY(:s) ORDER BY job",
            s=[f"model:{default_id}", f"model:{other_id}"],
        )
        assert jobs == [("embedding_backfill", {"reembed": False}), ("embedding_model_retire", {})]
    finally:
        await _cleanup()
        for (model_id,) in previous_default:
            await _execute("UPDATE embedding_models SET is_default = true WHERE id = :i", i=model_id)
        _alembic("upgrade", "head")
