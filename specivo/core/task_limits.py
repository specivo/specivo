"""Time limits of the Celery tasks, by task family, and the soft limit as seen from inside a task.

Every registered task gets a soft and a hard time limit. Past the soft limit
Celery raises ``SoftTimeLimitExceeded`` in the task, so it can stop cleanly;
past the hard limit the worker process running it is killed (its database
connections close, which releases its advisory locks). The limits come from
the task's decorator when it sets them, else from its family in
:data:`TASK_FAMILIES`. ``tests/unit/test_task_time_limits.py`` fails when a
registered task has neither.

Each family has one setting, its soft limit in seconds
(``CELERY_SOFT_TIME_LIMIT_<FAMILY>``); the hard limit is that plus
:func:`hard_limit_grace`. Kept apart from :class:`specivo.core.config.Settings`
(as the vector index settings are) because the limits are read when the
tasks are bound, which must not need a full configuration (``SECRET_KEY``).

**Stopping cleanly.** A task that runs a coroutine (``specivo.tasks._async.run_async``)
does not let the soft limit's exception land at a random point of the event
loop: the signal sets :func:`soft_limit_reached`, the corpus-wide maintenance
jobs check it before each batch (``specivo.services.maintenance_jobs.advance``)
and stop with their progress recorded, and the coroutine is cancelled shortly
after if it has not stopped by then, so its ``finally`` blocks (sessions,
locks) still run before the hard limit.
"""

from __future__ import annotations

import enum
from functools import lru_cache
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class TaskFamily(enum.StrEnum):
    """Groups of tasks that share a time limit."""

    #: Search index, embeddings, link graph and glossary updates of a few sources or one project.
    INDEXING = "indexing"
    #: Corpus-wide backfills, rebuilds and recomputations; the maintenance jobs resume where they stopped.
    MAINTENANCE = "maintenance"
    #: Report rollups and budget checks.
    REPORTS = "reports"
    #: Mail, outgoing webhooks and repository event deliveries.
    EMAIL = "email"
    #: Partitions and retention purges.
    RETENTION = "retention"
    #: Sweeps of expired or orphaned rows and files.
    CLEANUP = "cleanup"
    #: Scheduled jobs that fit none of the above, and tasks a plugin registers.
    DEFAULT = "default"


class TaskTimeLimitSettings(BaseSettings):
    """The soft time limit of each task family, in seconds (``CELERY_SOFT_TIME_LIMIT_<FAMILY>``)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    celery_soft_time_limit_indexing: int = Field(default=1800, ge=10)
    celery_soft_time_limit_maintenance: int = Field(default=6 * 3600, ge=10)
    celery_soft_time_limit_reports: int = Field(default=600, ge=10)
    celery_soft_time_limit_email: int = Field(default=300, ge=10)
    celery_soft_time_limit_retention: int = Field(default=3600, ge=10)
    celery_soft_time_limit_cleanup: int = Field(default=1800, ge=10)
    celery_soft_time_limit_default: int = Field(default=900, ge=10)

    def soft_limit(self, family: TaskFamily) -> int:
        return int(getattr(self, f"celery_soft_time_limit_{family.value}"))


@lru_cache
def get_task_time_limit_settings() -> TaskTimeLimitSettings:
    return TaskTimeLimitSettings()


_T = "specivo.tasks."

#: The family of every task that does not set its limits in its decorator.
TASK_FAMILIES: dict[str, TaskFamily] = {
    # Indexing: a few sources, or one project.
    f"{_T}embeddings.embed_search_sources": TaskFamily.INDEXING,
    f"{_T}embeddings.embed_conversation_chunks": TaskFamily.INDEXING,
    f"{_T}entity_links.rebuild_entity_links": TaskFamily.INDEXING,
    f"{_T}glossary.rematch_glossary": TaskFamily.INDEXING,
    f"{_T}link_suggestions.compute_similar_links": TaskFamily.INDEXING,
    f"{_T}concepts.extract_concepts": TaskFamily.INDEXING,
    f"{_T}conversations.suggest_requests": TaskFamily.INDEXING,
    # Maintenance: corpus-wide, resumable or idempotent.
    f"{_T}project_purge.purge_project": TaskFamily.MAINTENANCE,
    f"{_T}project_purge.dispatch_project_purges": TaskFamily.CLEANUP,
    f"{_T}embeddings.backfill_model_embeddings": TaskFamily.MAINTENANCE,
    f"{_T}embeddings.embed_missing_conversation_chunks": TaskFamily.MAINTENANCE,
    f"{_T}conversations.index_conversations": TaskFamily.MAINTENANCE,
    f"{_T}conversations.run_chat_history_imports": TaskFamily.MAINTENANCE,
    f"{_T}search.reindex_fts_task": TaskFamily.MAINTENANCE,
    f"{_T}audit_issue_ids.backfill_audit_issue_ids": TaskFamily.MAINTENANCE,
    f"{_T}entity_links.rebuild_link_graph_task": TaskFamily.MAINTENANCE,
    f"{_T}entity_links.queue_link_graph_backfill": TaskFamily.MAINTENANCE,
    f"{_T}glossary.queue_glossary_backfill": TaskFamily.MAINTENANCE,
    f"{_T}link_suggestions.sweep_similar_links": TaskFamily.MAINTENANCE,
    f"{_T}concepts.sweep_concept_extraction": TaskFamily.MAINTENANCE,
    f"{_T}vector_storage.drop_embedding_model": TaskFamily.MAINTENANCE,
    f"{_T}vector_storage.analyze_vector_tables": TaskFamily.MAINTENANCE,
    f"{_T}vector_storage.drop_retired_embedding_models": TaskFamily.MAINTENANCE,
    f"{_T}agent_sessions.backfill_agent_work_sessions": TaskFamily.MAINTENANCE,
    f"{_T}agent_sessions.rebuild_agent_work_sessions": TaskFamily.MAINTENANCE,
    f"{_T}ai_usage.recompute_ai_usage_costs": TaskFamily.MAINTENANCE,
    # Reports.
    f"{_T}ai_usage.check_ai_spend_budgets": TaskFamily.REPORTS,
    f"{_T}ai_usage.compact_ai_usage_rollup": TaskFamily.REPORTS,
    f"{_T}agent_sessions.refresh_active_agent_work_sessions": TaskFamily.REPORTS,
    # Mail and deliveries.
    f"{_T}notifications.send_notification_email": TaskFamily.EMAIL,
    f"{_T}notifications.deliver_notification_emails": TaskFamily.EMAIL,
    f"{_T}notifications.sweep_notification_emails": TaskFamily.EMAIL,
    f"{_T}conversations.sweep_request_gaps": TaskFamily.EMAIL,
    f"{_T}webhooks.deliver_webhook": TaskFamily.EMAIL,
    f"{_T}webhooks.sweep_webhook_deliveries": TaskFamily.EMAIL,
    f"{_T}repositories.process_repository_delivery": TaskFamily.EMAIL,
    f"{_T}repositories.sweep_repository_deliveries": TaskFamily.EMAIL,
    f"{_T}inbound_mail.process_inbound_message": TaskFamily.EMAIL,
    f"{_T}inbound_mail.sweep_inbound_messages": TaskFamily.EMAIL,
    # Partitions and retention.
    f"{_T}cleanup.ensure_audit_partitions": TaskFamily.RETENTION,
    f"{_T}conversations.ensure_conversation_partitions": TaskFamily.RETENTION,
    f"{_T}conversations.apply_conversation_retention": TaskFamily.RETENTION,
    f"{_T}conversations.run_conversation_erasures": TaskFamily.RETENTION,
    f"{_T}cleanup.drop_partition_exclusions": TaskFamily.RETENTION,
    f"{_T}cleanup.purge_wiki_trash": TaskFamily.RETENTION,
    f"{_T}cleanup.purge_old_notifications": TaskFamily.RETENTION,
    f"{_T}cleanup.purge_agent_work_activities": TaskFamily.RETENTION,
    f"{_T}cleanup.purge_credential_audit_logs": TaskFamily.RETENTION,
    f"{_T}cleanup.purge_search_impressions": TaskFamily.RETENTION,
    f"{_T}meetings.expire_meeting_media": TaskFamily.RETENTION,
    f"{_T}inbound_mail.purge_inbound_mail": TaskFamily.RETENTION,
    # Cleanup.
    f"{_T}cleanup.cleanup_expired_tokens": TaskFamily.CLEANUP,
    f"{_T}cleanup.sweep_orphan_attachments": TaskFamily.CLEANUP,
    f"{_T}conversations.sweep_conversation_orphans": TaskFamily.CLEANUP,
    f"{_T}external_images.sweep_external_image_copies": TaskFamily.CLEANUP,
    # Other scheduled jobs.
    f"{_T}recurring.generate_recurring_tasks": TaskFamily.DEFAULT,
    f"{_T}exchange_rates.fetch_exchange_rates": TaskFamily.DEFAULT,
    f"{_T}ai_model_prices.load_bundled_ai_model_prices": TaskFamily.DEFAULT,
    # Hands queued image copies to the worker; the copies set their own limits.
    f"{_T}external_images.dispatch_external_image_copies": TaskFamily.DEFAULT,
    # Not EMAIL: one run polls for up to POLL_RUN_SECONDS (480) plus one IMAP command
    # (300 by default), longer than the mail family's soft limit. Its beat lock lasts
    # at least until the hard limit.
    f"{_T}inbound_mail.poll_mail_sources": TaskFamily.DEFAULT,
}


#: Tasks that set no limits and are in no family, so they got the default family's (seen when bound).
unclassified_tasks: set[str] = set()


def hard_limit_grace(soft_limit: int) -> int:
    """Seconds between the soft and the hard limit: a tenth of the soft limit, at least 60.

    At least twice the shortest cancel grace (``specivo.tasks._async.cancel_grace``),
    so a cancelled coroutine has time to record where it stopped before the hard kill.
    """
    return max(60, soft_limit // 10)


def family_limits(family: TaskFamily, settings: TaskTimeLimitSettings | None = None) -> tuple[int, int]:
    """``(soft, hard)`` time limits of *family* in seconds."""
    soft = (settings or get_task_time_limit_settings()).soft_limit(family)
    return soft, soft + hard_limit_grace(soft)


class FamilyTimeLimits:
    """Celery ``task_annotations`` entry: the family's limits for a task whose decorator sets none.

    A task with limits of its own keeps them. A task that is in no family (one
    a plugin registers) gets the :attr:`TaskFamily.DEFAULT` limits.
    """

    def annotate(self, task: Any) -> dict[str, int] | None:
        if task.soft_time_limit is not None or task.time_limit is not None:
            return None
        if task.name not in TASK_FAMILIES:
            unclassified_tasks.add(task.name)
        soft, hard = family_limits(TASK_FAMILIES.get(task.name, TaskFamily.DEFAULT))
        return {"soft_time_limit": soft, "time_limit": hard}

    def annotate_any(self) -> None:
        return None


# ---------------------------------------------------------------------------
# The soft limit inside a running task
# ---------------------------------------------------------------------------

_soft_limit_reached = False


def mark_soft_limit_reached() -> None:
    """Record that the running task is past its soft limit (called from the worker's signal)."""
    global _soft_limit_reached
    _soft_limit_reached = True


def reset_soft_limit() -> None:
    """Forget a soft limit reached by an earlier task of this worker process."""
    global _soft_limit_reached
    _soft_limit_reached = False


def soft_limit_reached() -> bool:
    """Whether the running task is past its soft time limit."""
    return _soft_limit_reached


def raise_if_soft_limit_reached() -> None:
    """Stop a long loop at a clean point once the task is past its soft limit."""
    if _soft_limit_reached:
        raise SoftTimeLimitExceeded("The task reached its soft time limit; the next run resumes from here")
