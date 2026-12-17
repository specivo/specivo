"""Retention of agent work activity: the cutoff, the daily purge, and what it leaves alone.

``agent_work_activities`` holds the reporter's summary of each agent thread per
UTC day: counters, categories, the labelled timeline and, at higher levels,
names. It grows with every reporter push and is read for the work activity of
a session (session page, Agents tab, REST and MCP reads) and by the agent
sessions rebuild. ``AGENT_ACTIVITY_RETENTION_DAYS`` (default 400, ``0`` keeps
everything) bounds it: a row whose ``usage_date`` is before the cutoff
(today, UTC, minus that many days) is deleted by the daily purge.

What stays: the usage entries (tokens, costs, measured time, the ledger every
report and the daily rollup read), the agent sessions and their read model
rows. The default, 400 days, is the oldest day the ingest accepts at all
(see below), and above the security audit log's 12 months, which already
removes the Specivo steps of a session that old: a session page loses its
activity detail at about the same age it loses its steps.

Two guards keep a purge from being undone or from damaging what stays:

- **Ingest.** The reporter keeps the hash of what it sent and only sends a
  record again when it changed, but a new machine, a lost state file or a
  parser upgrade makes it send old records again, and the upsert key
  ``uq_agent_work_activities_user_key`` only dedups against rows that still
  exist. The ingest already refuses any record more than ``MAX_AGE_DAYS``
  (400) days old; the default retention is the same 400 days, so the purge
  only deletes what can no longer come back. A shorter retention adds its
  own check: a record dated before the cutoff is refused with ``expired`` (no
  retry), and ``GET`` reports the shorter ``max_age_days``.
- **Read model.** The agent sessions rebuild reads the activity rows. A client
  session whose usage entries all lie before the cutoff is *settled*: once
  its activity rows are gone, its rows are kept as they were last built
  (``AgentWorkSessionService.rebuild`` leaves it alone), so moving,
  excluding or deleting one of its old entries no longer changes them, and
  its subagent rows do not disappear with the activity they came from.

Why not monthly partitions: the reporter's upsert key ``(user_id,
idempotency_key)`` is a unique constraint, and a unique constraint on a
partitioned table must include the partition key, so the dedup would move to
``(user_id, idempotency_key, usage_date)``; converting the table also means
copying it. A batched delete on the ``usage_date`` index is enough for one
day's worth of rows a day.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date, timedelta

from sqlalchemy import Delete, any_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.services.batched_delete import delete_in_batches

logger = logging.getLogger(__name__)

#: Rows per purge transaction.
PURGE_BATCH = 2000
#: Seconds one purge run may spend before it leaves the rest to the next run.
PURGE_TIME_BUDGET_SECONDS = 600
#: Batches one run never goes past, whatever the time.
PURGE_MAX_BATCHES = 5000


def activity_cutoff(retention_days: int | None = None, *, today: date | None = None) -> date | None:
    """The first UTC day still kept; ``None`` when activity is kept forever.

    *retention_days* defaults to ``AGENT_ACTIVITY_RETENTION_DAYS``.
    """
    days = get_settings().agent_activity_retention_days if retention_days is None else retention_days
    if days <= 0:
        return None
    return (today or utcnow().date()) - timedelta(days=days)


def is_expired(usage_date: date, cutoff: date | None) -> bool:
    """Whether activity of *usage_date* is past retention."""
    return cutoff is not None and usage_date < cutoff


def is_settled(usage_dates: Sequence[date | None], cutoff: date | None = None) -> bool:
    """Whether a client session whose usage entries have these days is past activity retention.

    True when every day is before the cutoff (*cutoff* defaults to
    :func:`activity_cutoff`): its activity rows are, or will soon be, purged,
    so the agent sessions rebuild leaves its rows as last built.
    """
    cutoff = activity_cutoff() if cutoff is None else cutoff
    return cutoff is not None and bool(usage_dates) and all(d is not None and d < cutoff for d in usage_dates)


def purge_batch_statement(cutoff: date, batch_size: int) -> Delete:
    """Delete at most *batch_size* rows dated before *cutoff*.

    The ids are fetched first (an InitPlan on ``ix_agent_work_activities_usage_date``)
    and deleted by ``id = ANY(array)``, the shape of the webhook purge, so a
    generic plan never joins the batch against the whole table. ``SKIP
    LOCKED``: a row a resend is rewriting right now waits for the next batch.
    """
    batch = (
        select(AgentWorkActivity.id)
        .where(AgentWorkActivity.usage_date < cutoff)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    return delete(AgentWorkActivity).where(AgentWorkActivity.id == any_(func.array(batch.scalar_subquery())))


async def purge_expired_activities(
    session: AsyncSession,
    retention_days: int,
    *,
    batch_size: int = PURGE_BATCH,
    time_budget: float = PURGE_TIME_BUDGET_SECONDS,
    max_batches: int = PURGE_MAX_BATCHES,
) -> int:
    """Delete the activity rows past *retention_days*, batch by batch; returns how many.

    Each batch is committed on its own. ``0`` keeps everything. A run stops
    when nothing is left, or when its time budget or batch cap is spent (the
    next run goes on).
    """
    cutoff = activity_cutoff(retention_days)
    if cutoff is None:
        return 0
    run = await delete_in_batches(
        session,
        purge_batch_statement(cutoff, batch_size),
        batch_size=batch_size,
        time_budget=time_budget,
        max_batches=max_batches,
    )
    if run.stopped_early:
        logger.info("Agent activity purge: stopped after %d batches; the next run goes on", run.batches)
    return run.deleted
