"""AI usage tasks: recompute costs after a price change, and check the AI spend budgets.

``recompute_ai_usage_costs`` is started from the admin price page ("recompute
the affected range") or the REST route ``POST /api/v1/admin/ai-usage/recompute/``.
Each entry is re-priced at its own ``priced_at``; one audit event records the
totals before and after.

``check_ai_spend_budgets`` runs hourly from beat (``check-ai-spend-budgets``)
under a Redis lock, like the wiki trash purge: it records the budget
thresholds reached this month and mails the administrators and account
holders (:mod:`specivo.services.ai_spend_budget_service`).

``compact_ai_usage_rollup`` runs every minute from beat
(``compact-ai-usage-rollup``): it folds the deltas the entry triggers
appended into ``ai_usage_daily`` (:func:`specivo.services.ai_usage_rollup.
compact_rollup`, under a PostgreSQL advisory lock so only one runs). The
budget check runs one first too. Failures are logged as errors; the admin
dashboard warns when the oldest pending delta is older than 15 minutes.
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)


@celery_app.task(ignore_result=True)
def recompute_ai_usage_costs(
    actor_id: int | None, start: str, end: str, provider: str | None = None, model: str | None = None
) -> None:
    """Re-price the entries whose ``priced_at`` lies in ``[start, end)`` (ISO instants)."""
    try:
        run_async(recompute_ai_usage_costs_async(actor_id, start, end, provider, model))
    except Exception:
        logger.exception("Recomputing AI usage costs failed")


async def recompute_ai_usage_costs_async(
    actor_id: int | None, start: str, end: str, provider: str | None = None, model: str | None = None
) -> None:
    from specivo.services.ai_usage_service import AiUsageService
    from specivo.tasks._async import task_session

    async with task_session() as session:
        outcome = await AiUsageService().recompute_range(
            session,
            actor_id=actor_id,
            start=datetime.fromisoformat(start),
            end=datetime.fromisoformat(end),
            provider=provider,
            model=model,
        )
        await session.commit()
    logger.info("Recomputed AI usage costs: %d entries read, %d changed", outcome.entries, outcome.changed)


_BUDGET_CHECK_LOCK_KEY = "specivo:check_ai_spend_budgets"
_BUDGET_CHECK_LOCK_TIMEOUT = 900  # seconds


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def check_ai_spend_budgets(self) -> None:
    """Alert at the thresholds the AI spend budgets reached this month (each once per month)."""
    try:
        run_async(check_ai_spend_budgets_async())
    except Exception as exc:
        logger.warning("AI spend budget check failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def check_ai_spend_budgets_async(today: date | None = None) -> int:
    """One run of the check under the beat lock: record the alerts, commit, then queue the mails.

    Returns how many alerts were sent (0 when another worker holds the lock).
    The mails are queued only after the alert rows are committed, so a run
    that fails before the commit sends nothing and the next run tries again.
    """
    from specivo.services.ai_spend_budget_service import AiSpendBudgetService
    from specivo.tasks._async import task_session

    async with beat_lock(_BUDGET_CHECK_LOCK_KEY, _BUDGET_CHECK_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("AI spend budget check skipped — another worker holds the lock")
            return 0
        # Reads are exact either way; folding first keeps them fast, and keeps the log short even when
        # the minute compaction does not run. A failure is logged and the check goes on.
        try:
            await compact_ai_usage_rollup_async()
        except Exception as exc:  # noqa: BLE001 - the check goes on without the fold; reads are exact either way
            logger.error("AI usage rollup compaction before the budget check failed: %s", describe_error(exc))
        service = AiSpendBudgetService()
        async with task_session() as session:
            outcome = await service.check(session, today=today)
            await session.commit()
        mails = service.notify(outcome.alerts)
    if outcome.alerts:
        logger.info(
            "AI spend budget check: %d budgets, %d alerts, %d mails queued",
            outcome.budgets,
            len(outcome.alerts),
            mails,
        )
    return len(outcome.alerts)


@celery_app.task(ignore_result=True)
def compact_ai_usage_rollup() -> None:
    """Fold the pending AI usage deltas into the daily rollup (reads are exact either way)."""
    try:
        run_async(compact_ai_usage_rollup_async())
    except Exception as exc:  # noqa: BLE001 - task boundary: the next run folds what this one left
        logger.error("AI usage rollup compaction failed: %s", describe_error(exc))


async def compact_ai_usage_rollup_async() -> int | None:
    """One compaction, committed: the delta rows moved, or None when another run holds the lock."""
    from specivo.services.ai_usage_rollup import compact_rollup
    from specivo.tasks._async import task_session

    async with task_session() as session:
        done = await compact_rollup(session)
        await session.commit()
    if done is None:
        logger.debug("AI usage rollup compaction skipped: another run holds the lock")
        return None
    if done.moved:
        logger.debug("AI usage rollup: %d deltas into %d keys, %d keys emptied", done.moved, done.keys, done.deleted)
    return done.moved
