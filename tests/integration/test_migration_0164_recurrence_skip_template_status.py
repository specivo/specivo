"""Migration 0164 allows a template-status refusal and preserves its skip on downgrade."""

from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError

from tests.integration.test_migration_0162_recurrence_skip_issue_tracking_off import (
    _alembic,
    _cleanup,
    _seed,
    _skip,
    _skips,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


async def test_a_template_status_refusal_survives_downgrade_as_a_skip() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0163")
        await _seed()
        await _skip(2, "issue_tracking_off")
        with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_reason"):
            await _skip(3, "template_status_not_allowed")

        _alembic("upgrade", "0164")
        await _skip(3, "template_status_not_allowed")
        assert (await _skips())[3] == ("skip", "template_status_not_allowed")

        _alembic("downgrade", "-1")
        assert await _skips() == {
            1: ("skip", "author_inactive"),
            2: ("skip", "issue_tracking_off"),
            3: ("skip", None),
        }
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
