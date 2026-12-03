"""The models and the migrated test database agree: ``alembic check`` finds nothing to generate.

When a model and the migrations drift apart, ``make migrate-gen`` writes a
migration that would undo the difference (drop a table, an index or a partition),
and someone has to prune it by hand. This test runs the same comparison on the test
database, which the suite expects at head, so drift fails the build where it starts.

It runs ``alembic check`` in a subprocess, so the comparison uses ``alembic/env.py``
exactly as ``make migrate-gen`` does, filters included. It only reads the catalogue,
so it runs in the normal (non-serial) pass.

A failure means either a model change without a migration (add one with
``make migrate-gen``), a migration without the model change, or an object only
migrations manage (add it to ``_MIGRATION_ONLY`` in ``alembic/env.py``, with the
reason).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_alembic_check_finds_no_changes_at_head() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "No new upgrade operations detected" in output, output
