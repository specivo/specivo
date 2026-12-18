"""The hourly AI spend budget check: its beat entry, its lock, and that mails go out only after the commit.

The check itself (``AiSpendBudgetService.check``) is tested against the
database in ``tests/services/test_ai_spend_budgets``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from specivo.services.ai_spend_budget_service import BudgetCheck, PendingAlert

pytestmark = pytest.mark.unit


@asynccontextmanager
async def _held_lock(*_args, **_kwargs):
    yield True


@asynccontextmanager
async def _lock_held_elsewhere(*_args, **_kwargs):
    yield False


def _session():
    session = MagicMock()
    session.commit = AsyncMock()

    @asynccontextmanager
    async def fake_session():
        yield session

    return session, fake_session


class TestBeatSchedule:
    def test_the_check_runs_hourly(self):
        from specivo.tasks import celery_app

        entry = celery_app.conf.beat_schedule["check-ai-spend-budgets"]
        assert entry["task"] == "specivo.tasks.ai_usage.check_ai_spend_budgets"
        assert entry["schedule"] == 3600

    def test_task_is_registered(self):
        from specivo.tasks import celery_app

        assert "specivo.tasks.ai_usage.check_ai_spend_budgets" in celery_app.tasks


class TestCheckRun:
    async def test_mails_are_queued_after_the_alerts_are_committed(self, caplog):
        from specivo.tasks.ai_usage import check_ai_spend_budgets_async

        session, fake_session = _session()
        order: list[str] = []
        session.commit.side_effect = lambda: order.append("commit")
        alert = MagicMock(spec=PendingAlert)
        check = AsyncMock(return_value=BudgetCheck(budgets=2, alerts=[alert]))

        def notify(alerts):
            order.append("notify")
            assert list(alerts) == [alert]
            return 3

        with (
            patch("specivo.tasks.ai_usage.beat_lock", _held_lock),
            patch("specivo.tasks.ai_usage.compact_ai_usage_rollup_async", AsyncMock(return_value=0)),
            patch("specivo.tasks._async.task_session", fake_session),
            patch("specivo.services.ai_spend_budget_service.AiSpendBudgetService.check", check),
            patch("specivo.services.ai_spend_budget_service.AiSpendBudgetService.notify", side_effect=notify),
            caplog.at_level("INFO", logger="specivo.tasks.ai_usage"),
        ):
            sent = await check_ai_spend_budgets_async(today=date(2026, 3, 31))

        assert sent == 1
        check.assert_awaited_once_with(session, today=date(2026, 3, 31))
        assert order == ["commit", "notify"]
        assert "2 budgets, 1 alerts, 3 mails queued" in caplog.text

    async def test_the_rollup_is_compacted_before_the_check(self):
        from specivo.tasks.ai_usage import check_ai_spend_budgets_async

        _session_obj, fake_session = _session()
        order: list[str] = []
        compact = AsyncMock(side_effect=lambda: order.append("compact"))
        check = AsyncMock(side_effect=lambda *_a, **_k: order.append("check") or BudgetCheck(budgets=0, alerts=[]))
        with (
            patch("specivo.tasks.ai_usage.beat_lock", _held_lock),
            patch("specivo.tasks.ai_usage.compact_ai_usage_rollup_async", compact),
            patch("specivo.tasks._async.task_session", fake_session),
            patch("specivo.services.ai_spend_budget_service.AiSpendBudgetService.check", check),
            patch("specivo.services.ai_spend_budget_service.AiSpendBudgetService.notify", return_value=0),
        ):
            await check_ai_spend_budgets_async(today=date(2026, 3, 31))
        assert order == ["compact", "check"]

    async def test_a_failed_compaction_is_an_error_and_the_check_still_runs(self, caplog):
        from specivo.tasks.ai_usage import check_ai_spend_budgets_async

        _session_obj, fake_session = _session()
        check = AsyncMock(return_value=BudgetCheck(budgets=0, alerts=[]))
        with (
            patch("specivo.tasks.ai_usage.beat_lock", _held_lock),
            patch("specivo.tasks.ai_usage.compact_ai_usage_rollup_async", AsyncMock(side_effect=RuntimeError("x"))),
            patch("specivo.tasks._async.task_session", fake_session),
            patch("specivo.services.ai_spend_budget_service.AiSpendBudgetService.check", check),
            patch("specivo.services.ai_spend_budget_service.AiSpendBudgetService.notify", return_value=0),
            caplog.at_level("INFO", logger="specivo.tasks.ai_usage"),
        ):
            await check_ai_spend_budgets_async(today=date(2026, 3, 31))
        check.assert_awaited_once()
        assert any(r.levelname == "ERROR" and "RuntimeError" in r.getMessage() for r in caplog.records)

    def test_the_compaction_task_logs_a_failure_as_an_error(self, caplog):
        from specivo.tasks.ai_usage import compact_ai_usage_rollup

        def failing(coro):
            coro.close()
            raise RuntimeError("db down")

        with (
            patch("specivo.tasks.ai_usage.run_async", side_effect=failing),
            caplog.at_level("INFO", logger="specivo.tasks.ai_usage"),
        ):
            compact_ai_usage_rollup.run()
        assert any(r.levelname == "ERROR" and "RuntimeError" in r.getMessage() for r in caplog.records)

    def test_the_compaction_runs_every_minute(self):
        from specivo.tasks import celery_app

        entry = celery_app.conf.beat_schedule["compact-ai-usage-rollup"]
        assert entry["task"] == "specivo.tasks.ai_usage.compact_ai_usage_rollup"
        assert entry["schedule"] == 60
        assert "specivo.tasks.ai_usage.compact_ai_usage_rollup" in celery_app.tasks

    async def test_skips_while_another_run_holds_the_lock(self):
        from specivo.tasks.ai_usage import check_ai_spend_budgets_async

        check = AsyncMock()
        with (
            patch("specivo.tasks.ai_usage.beat_lock", _lock_held_elsewhere),
            patch("specivo.services.ai_spend_budget_service.AiSpendBudgetService.check", check),
        ):
            assert await check_ai_spend_budgets_async() == 0
        check.assert_not_awaited()

    def test_a_failed_run_is_retried(self):
        from specivo.tasks.ai_usage import check_ai_spend_budgets

        def failing(coro):
            coro.close()
            raise RuntimeError("db down")

        with (
            patch("specivo.tasks.ai_usage.run_async", side_effect=failing),
            patch.object(check_ai_spend_budgets, "retry", side_effect=RuntimeError("retry")) as retry,
            pytest.raises(RuntimeError, match="retry"),
        ):
            check_ai_spend_budgets.run()
        retry.assert_called_once()
