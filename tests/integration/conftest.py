"""Fixtures shared by the integration tests.

``canary`` is the canary world of the meetings leak suite (``leak_world``), built afresh for each test.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.leak_world import MEETINGS_SOURCE, CanaryWorld, prepare
from tests.integration.meeting_world import forget_audit_throttle


@pytest.fixture
async def canary(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> CanaryWorld:
    """The canary world: a restricted meeting whose every field carries a canary string, and its readers."""
    await forget_audit_throttle()
    return await MEETINGS_SOURCE.build(client, db_session, prepare(monkeypatch, tmp_path))
