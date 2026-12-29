"""Celery task configuration.

Settings are resolved lazily to avoid import-time get_settings() calls
that fail in CI/test environments where env vars aren't yet set.
"""

import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import after_setup_logger, after_setup_task_logger, worker_init, worker_process_init

from specivo.core.celery_beat import default_schedule_file
from specivo.core.constants import CONVERSATION_RETENTION_AT
from specivo.core.task_limits import FamilyTimeLimits

# Use REDIS_URL env var directly for the broker — avoids triggering
# pydantic-settings validation (which requires SECRET_KEY etc.) at import time.
_broker = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# Beat cadence for the recurring-task poller. Mirrors
# Settings.recurring_tasks_beat_interval_seconds (default 3600); kept as a
# literal here to avoid importing pydantic Settings at module import time
# (which would force SECRET_KEY etc. to be set just to load the worker).
_RECURRING_BEAT_INTERVAL_SECONDS = int(os.environ.get("RECURRING_TASKS_BEAT_INTERVAL_SECONDS", "3600"))

# Mirrors specivo.core.constants.WEBHOOK_SWEEP_INTERVAL_SECONDS; a literal for the same reason.
_WEBHOOK_SWEEP_INTERVAL_SECONDS = 60
# How often due notification e-mail is sent (delayed mail, and mail whose hand-off at commit was lost).
_NOTIFICATION_EMAIL_SWEEP_INTERVAL_SECONDS = 60
# How often inbound mail whose hand-off was lost, whose retry is due or whose claim went stale is queued.
_INBOUND_MAIL_SWEEP_INTERVAL_SECONDS = 60
# Mirrors Settings.mail_in_poll_interval_seconds (default 60), read from the environment for the same reason.
_MAIL_IN_POLL_INTERVAL_SECONDS = int(os.environ.get("MAIL_IN_POLL_INTERVAL_SECONDS", "60"))
# Mirrors specivo.tasks.agent_sessions.REFRESH_INTERVAL_SECONDS; a literal for the same reason.
_AGENT_SESSIONS_REFRESH_INTERVAL_SECONDS = 300
#: How often the AI usage deltas are folded into the daily rollup. Reads are exact without it;
#: it only keeps the delta log (which every report also reads) short.
_AI_USAGE_COMPACT_INTERVAL_SECONDS = 60
# Mirrors specivo.core.constants.REPOSITORY_SWEEP_INTERVAL_SECONDS; a literal for the same reason.
_REPOSITORY_SWEEP_INTERVAL_SECONDS = 60
# Mirrors specivo.services.audit_throttle.SWEEP_INTERVAL_SECONDS; a literal for the same reason.
_AUDIT_THROTTLE_SWEEP_INTERVAL_SECONDS = 120
# Mirrors specivo.tasks.valkey_memory.CHECK_INTERVAL_SECONDS; a literal for the same reason.
_VALKEY_MEMORY_CHECK_INTERVAL_SECONDS = 300

# Queue for the tasks that run the embedding model. Each worker process that
# embeds loads its own copy of the model (several hundred MB), so these tasks go
# to a queue of their own, consumed by the single-process ``celery-embeddings``
# service, while ``celery-worker`` keeps the default queue. Set
# EMBEDDING_QUEUE=celery to run them in the general worker instead.
EMBEDDING_QUEUE = os.environ.get("EMBEDDING_QUEUE", "embeddings")

# Queue for the tasks that run a native media tool (ffprobe) on an uploaded file.
# A crafted file may exploit a decoder bug, so these tasks run in the isolated
# ``celery-media`` service (no database URL or secret key, Valkey its only
# route as an ACL user limited to this queue and ``media:*`` keys, attachments
# read-only); they leave JSON in Valkey and a task on the default queue
# collects and stores it. Set MEDIA_QUEUE=celery to run them in the general worker
# instead (installs without Compose), at the cost of that isolation.
MEDIA_QUEUE = os.environ.get("MEDIA_QUEUE", "media")
# Set in the isolated media worker: it runs only media tool tasks, which need
# neither the plugins nor the main settings (it has no database URL or secret key).
MEDIA_WORKER = os.environ.get("SPECIVO_MEDIA_WORKER", "") == "1"
# Mirrors specivo.tasks.meetings.PROBE_SWEEP_INTERVAL_SECONDS; a literal for the same reason.
_MEDIA_PROBE_SWEEP_INTERVAL_SECONDS = 3600
# Mirrors specivo.tasks.media.REPORT_INTERVAL_SECONDS; a literal for the same reason.
_MEDIA_REPORT_INTERVAL_SECONDS = 3600
# Mirrors specivo.tasks.speech.POLL_INTERVAL_SECONDS; a literal for the same reason.
_SPEECH_POLL_INTERVAL_SECONDS = 120
# Mirrors specivo.tasks.speech.SWEEP_INTERVAL_SECONDS; a literal for the same reason.
_SPEECH_SWEEP_INTERVAL_SECONDS = 600

celery_app = Celery("specivo")
celery_app.config_from_object(
    {
        "broker_url": _broker,
        "result_backend": _broker,
        "task_serializer": "json",
        "result_serializer": "json",
        "accept_content": ["json"],
        "timezone": "UTC",
        # Soft and hard time limits of every task: its decorator's, else its family's
        # (specivo.core.task_limits, CELERY_SOFT_TIME_LIMIT_<FAMILY>).
        "task_annotations": [FamilyTimeLimits()],
        "task_routes": {
            "specivo.tasks.embeddings.embed_search_sources": {"queue": EMBEDDING_QUEUE},
            "specivo.tasks.embeddings.backfill_model_embeddings": {"queue": EMBEDDING_QUEUE},
            "specivo.tasks.embeddings.embed_conversation_chunks": {"queue": EMBEDDING_QUEUE},
            "specivo.tasks.embeddings.embed_missing_conversation_chunks": {"queue": EMBEDDING_QUEUE},
            "specivo.tasks.media.probe_media_file": {"queue": MEDIA_QUEUE},
            "specivo.tasks.media.refresh_media_tools_report": {"queue": MEDIA_QUEUE},
        },
        # Beat's schedule (a pickle) lives in a private 0700 directory, never in
        # the working directory or a shared temp dir; see specivo/core/celery_beat.py.
        "beat_scheduler": "specivo.core.celery_beat:PrivateStateScheduler",
        "beat_schedule_filename": default_schedule_file(),
        "beat_schedule": {
            "cleanup-expired-tokens": {
                "task": "specivo.tasks.cleanup.cleanup_expired_tokens",
                "schedule": 3600,  # every hour
            },
            "ensure-audit-partitions": {
                "task": "specivo.tasks.cleanup.ensure_audit_partitions",
                "schedule": 86400,  # daily
            },
            # Attach constraints a failed partition run left on a default: they refuse writes of their month.
            "drop-partition-exclusions": {
                "task": "specivo.tasks.cleanup.drop_partition_exclusions",
                "schedule": 900,  # every 15 minutes
            },
            # Month partitions of the conversation kinds in use (also run once at worker start).
            "ensure-conversation-partitions": {
                "task": "specivo.tasks.conversations.ensure_conversation_partitions",
                "schedule": 86400,  # daily
            },
            "dispatch-project-purges": {
                "task": "specivo.tasks.project_purge.dispatch_project_purges",
                "schedule": 60,
                "options": {"expires": 55},
            },
            # The search index of meetings and chats, then the embeddings a lost task left out
            # (also queued at worker start).
            "index-conversations": {
                "task": "specivo.tasks.conversations.index_conversations",
                "schedule": crontab(minute=50, hour=2),
            },
            # Conversations past CONVERSATION_RETENTION_*_MONTHS, or the days a project or a chat asks for.
            "apply-conversation-retention": {
                "task": "specivo.tasks.conversations.apply_conversation_retention",
                "schedule": crontab(minute=CONVERSATION_RETENTION_AT.minute, hour=CONVERSATION_RETENTION_AT.hour),
            },
            # Confirmed requests to erase a person (also queued by the confirmation).
            "run-conversation-erasures": {
                "task": "specivo.tasks.conversations.run_conversation_erasures",
                "schedule": 600.0,
                "options": {"expires": 590},
            },
            # Imports of chats' older history from export files (also queued when one starts).
            "run-chat-history-imports": {
                "task": "specivo.tasks.conversations.run_chat_history_imports",
                "schedule": 600.0,
                "options": {"expires": 590},
            },
            "purge-wiki-trash": {
                "task": "specivo.tasks.cleanup.purge_wiki_trash",
                "schedule": 86400,  # daily
            },
            "purge-old-notifications": {
                "task": "specivo.tasks.cleanup.purge_old_notifications",
                "schedule": 86400,  # daily
            },
            # Agent work activity past AGENT_ACTIVITY_RETENTION_DAYS (usage entries stay).
            "purge-agent-work-activities": {
                "task": "specivo.tasks.cleanup.purge_agent_work_activities",
                "schedule": crontab(minute=20, hour=2),
            },
            # Credential audit rows past CREDENTIAL_AUDIT_RETENTION_MONTHS (issued credentials stay).
            "purge-credential-audit-logs": {
                "task": "specivo.tasks.cleanup.purge_credential_audit_logs",
                "schedule": crontab(minute=25, hour=2),
            },
            # Search impressions past SEARCH_IMPRESSION_RETENTION_DAYS (the audit rows with the queries stay).
            "purge-search-impressions": {
                "task": "specivo.tasks.cleanup.purge_search_impressions",
                "schedule": crontab(minute=27, hour=2),
            },
            # Meeting recordings past their project's meeting_media_retention_days (transcripts stay).
            "expire-meeting-media": {
                "task": "specivo.tasks.meetings.expire_meeting_media",
                "schedule": crontab(minute=30, hour=2),
            },
            # Upload files a killed process left behind (``.media-*.part``), hourly: they count
            # against the attachments volume's free space until removed.
            "sweep-stale-media-parts": {
                "task": "specivo.tasks.meetings.sweep_stale_media_parts",
                "schedule": crontab(minute=35),
                "options": {"expires": 3000},
            },
            # Copies of external images waiting for their download: a small batch a minute
            # (EXTERNAL_IMAGE_COPY_BATCH), so they never crowd out mail and notifications.
            "dispatch-external-image-copies": {
                "task": "specivo.tasks.external_images.dispatch_external_image_copies",
                "schedule": 60,
                "options": {"expires": 55},
            },
            # Copies of external images (copy mode) nobody asked for in a month and no text holds.
            "sweep-external-image-copies": {
                "task": "specivo.tasks.external_images.sweep_external_image_copies",
                "schedule": crontab(minute=45, hour=2),
            },
            "sweep-orphan-attachments": {
                "task": "specivo.tasks.cleanup.sweep_orphan_attachments",
                "schedule": crontab(minute=40, hour=2),
            },
            # Conversations whose project or owner is gone, member rows of deleted users (reported),
            # and meeting conversations whose access drifted from the meeting's (repaired).
            "sweep-conversation-orphans": {
                "task": "specivo.tasks.conversations.sweep_conversation_orphans",
                "schedule": crontab(minute=50, hour=2),
            },
            # Client requests of chats that wait too long: who is responsible is told, then the managers.
            "sweep-request-gaps": {
                "task": "specivo.tasks.conversations.sweep_request_gaps",
                "schedule": 300.0,
            },
            # The media worker says again what it found (the report expires without it), so the
            # admin dashboard and the probe sweep know a media worker is there.
            "refresh-media-tools-report": {
                "task": "specivo.tasks.media.refresh_media_tools_report",
                "schedule": _MEDIA_REPORT_INTERVAL_SECONDS,
                "options": {"expires": _MEDIA_REPORT_INTERVAL_SECONDS - 60},
            },
            # Recordings still waiting for their metadata (a probe lost with a broker or media worker
            # that was down, or stored before the metadata existed): queue their probe again.
            "sweep-media-probes": {
                "task": "specivo.tasks.meetings.sweep_media_probes",
                "schedule": _MEDIA_PROBE_SWEEP_INTERVAL_SECONDS,
                "options": {"expires": _MEDIA_PROBE_SWEEP_INTERVAL_SECONDS - 60},
            },
            # Speech service jobs Specivo still considers open: hand off those that ended (the fallback
            # when no webhook came; how results come back in poll mode). Nothing without a connection.
            "poll-speech-jobs": {
                "task": "specivo.tasks.speech.poll_speech_jobs",
                "schedule": _SPEECH_POLL_INTERVAL_SECONDS,
                "options": {"expires": _SPEECH_POLL_INTERVAL_SECONDS - 10},
            },
            # Meeting speech jobs: send again an upload the broker lost, delete at the service what a
            # finished job left there, and drop transcripts nobody imported within seven days.
            "sweep-speech-jobs": {
                "task": "specivo.tasks.speech.sweep_speech_jobs",
                "schedule": _SPEECH_SWEEP_INTERVAL_SECONDS,
                "options": {"expires": _SPEECH_SWEEP_INTERVAL_SECONDS - 60},
            },
            # Budget thresholds alert once per month; hourly keeps an overnight agent run from
            # going unnoticed until the next day.
            "check-ai-spend-budgets": {
                "task": "specivo.tasks.ai_usage.check_ai_spend_budgets",
                "schedule": 3600,  # hourly
            },
            # The AI usage deltas the entry triggers append, folded into ai_usage_daily (one run at a
            # time under an advisory lock; a run that finds another skips).
            "compact-ai-usage-rollup": {
                "task": "specivo.tasks.ai_usage.compact_ai_usage_rollup",
                "schedule": _AI_USAGE_COMPACT_INTERVAL_SECONDS,
                "options": {"expires": _AI_USAGE_COMPACT_INTERVAL_SECONDS - 10},
            },
            # Agent sessions read model: rows of the windows active lately (their last activity, end and
            # client are not written live). Bounded per run; reporter data is rebuilt after each ingest.
            "refresh-active-agent-work-sessions": {
                "task": "specivo.tasks.agent_sessions.refresh_active_agent_work_sessions",
                "schedule": _AGENT_SESSIONS_REFRESH_INTERVAL_SECONDS,
            },
            "sweep-webhook-deliveries": {
                "task": "specivo.tasks.webhooks.sweep_webhook_deliveries",
                "schedule": _WEBHOOK_SWEEP_INTERVAL_SECONDS,
            },
            "sweep-notification-emails": {
                "task": "specivo.tasks.notifications.sweep_notification_emails",
                "schedule": _NOTIFICATION_EMAIL_SWEEP_INTERVAL_SECONDS,
            },
            # Inbound mail: messages whose hand-off was lost, retries that are due, stale claims.
            # Does nothing while incoming mail is switched off.
            "sweep-inbound-messages": {
                "task": "specivo.tasks.inbound_mail.sweep_inbound_messages",
                "schedule": _INBOUND_MAIL_SWEEP_INTERVAL_SECONDS,
                "options": {"expires": _INBOUND_MAIL_SWEEP_INTERVAL_SECONDS - 10},
            },
            # IMAP mail sources, each active one once per run. Does nothing while incoming mail is off.
            "poll-mail-sources": {
                "task": "specivo.tasks.inbound_mail.poll_mail_sources",
                "schedule": _MAIL_IN_POLL_INTERVAL_SECONDS,
                "options": {"expires": max(_MAIL_IN_POLL_INTERVAL_SECONDS - 5, 5)},
            },
            # Raw inbound mail past MAIL_IN_RAW_RETENTION_DAYS, log rows past MAIL_IN_LOG_RETENTION_DAYS.
            "purge-inbound-mail": {
                "task": "specivo.tasks.inbound_mail.purge_inbound_mail",
                "schedule": crontab(minute=45, hour=2),
            },
            # Throttled audit rows (on_behalf_of_refused, auth_failure): the count of a key that stopped
            # repeating is written as a summary row once its window has closed, not only on its next row.
            "sweep-audit-throttle": {
                "task": "specivo.tasks.audit_throttle.sweep_audit_throttle",
                "schedule": _AUDIT_THROTTLE_SWEEP_INTERVAL_SECONDS,
                # A run still queued when the next is due is dropped, never stacked up.
                "options": {"expires": _AUDIT_THROTTLE_SWEEP_INTERVAL_SECONDS - 10},
            },
            # Valkey runs without an eviction policy (it is the broker and the rate-limit store):
            # a warning in the worker's log while its memory is past VALKEY_MEMORY_WARN_MB.
            "check-valkey-memory": {
                "task": "specivo.tasks.valkey_memory.check_valkey_memory",
                "schedule": _VALKEY_MEMORY_CHECK_INTERVAL_SECONDS,
                "options": {"expires": _VALKEY_MEMORY_CHECK_INTERVAL_SECONDS - 10},
            },
            "sweep-repository-deliveries": {
                "task": "specivo.tasks.repositories.sweep_repository_deliveries",
                "schedule": _REPOSITORY_SWEEP_INTERVAL_SECONDS,
                "options": {"expires": _REPOSITORY_SWEEP_INTERVAL_SECONDS - 5},
            },
            # Suggested links from the embeddings: recomputed per project once a day, on top of the
            # incremental updates queued whenever an issue or page is embedded again.
            "sweep-similar-links": {
                "task": "specivo.tasks.link_suggestions.sweep_similar_links",
                "schedule": crontab(minute=40, hour=3),
            },
            # Planner statistics of the vector tables' partitioned parents, which autovacuum never
            # analyzes (it does their partitions). After the nightly link sweep has written vectors.
            "analyze-vector-tables": {
                "task": "specivo.tasks.vector_storage.analyze_vector_tables",
                "schedule": crontab(minute=0, hour=4),
            },
            # Retired embedding models past EMBEDDING_RETIRED_DROP_AFTER_DAYS: their vectors and rows dropped.
            "drop-retired-embedding-models": {
                "task": "specivo.tasks.vector_storage.drop_retired_embedding_models",
                "schedule": crontab(minute=5, hour=4),
            },
            # Concept extraction with each project's own AI provider: only projects that switched
            # it on, and only their changed issues and pages, up to each project's run limit.
            "sweep-concept-extraction": {
                "task": "specivo.tasks.concepts.sweep_concept_extraction",
                "schedule": crontab(minute=10, hour=4),
            },
            "queue-link-graph-backfill": {
                "task": "specivo.tasks.entity_links.queue_link_graph_backfill",
                "schedule": 3600,  # every hour
            },
            "generate-recurring-tasks": {
                "task": "specivo.tasks.recurring.generate_recurring_tasks",
                "schedule": _RECURRING_BEAT_INTERVAL_SECONDS,
            },
            # Daily, after the ECB publishes (about 16:00 CET, 14:00-15:00 UTC).
            # Does nothing unless an administrator switched the fetch on.
            "fetch-exchange-rates": {
                "task": "specivo.tasks.exchange_rates.fetch_exchange_rates",
                "schedule": crontab(minute=15, hour=16),
            },
        },
    }
)


if MEDIA_WORKER:
    # The isolated media worker logs in as a Valkey ACL user that may touch only its own queue
    # and ``media:*`` keys (``specivo.core.media_tools.media_acl_rules``). So it consumes without
    # acknowledgement emulation (shared ``unacked*`` keys) and priority sub-queues, takes no
    # remote control (pub/sub), sends no events and stores no Celery results: a task writes its
    # own result under ``media:result:<task id>``, and a main worker collects it.
    # Not dumpable either: a tool taken over through a decoder bug cannot read this process's
    # environment (its Valkey password) through /proc. Fail closed: where that cannot be set,
    # the worker does not start (NotIsolatedError), and every tool run checks it again.
    from specivo.core.media_tools import require_not_dumpable

    require_not_dumpable()
    from kombu import Exchange, Queue

    celery_app.conf.update(
        # Consume the list only: declaring the queue would write the exchange's binding set, which
        # decides where messages go. The main side declares it when it publishes.
        task_queues=[Queue(MEDIA_QUEUE, Exchange(MEDIA_QUEUE), routing_key=MEDIA_QUEUE, no_declare=True)],
        broker_transport_options={"ack_emulation": False, "priority_steps": [0]},
        result_backend=None,
        task_ignore_result=True,
        worker_enable_remote_control=False,
        worker_send_task_events=False,
    )


@after_setup_logger.connect
@after_setup_task_logger.connect
def _redact_worker_logs(**_kwargs) -> None:
    """Put the log redaction (feed tokens, database row details) on the handlers Celery just set up.

    Covers the worker, the beat and the media worker, and ``celery.app.trace``
    (a failed task's traceback). httpx and httpcore are kept at WARNING too:
    they log each request URL, and an image URL the copy task fetches can
    carry a token.
    """
    from specivo.core.logging import install_feed_token_redaction, quiet_http_client_logs

    quiet_http_client_logs()
    install_feed_token_redaction()


# A forked or solo worker keeps the registries installed by worker_init.
_worker_plugins_loaded = False


def _load_worker_plugins() -> None:
    global _worker_plugins_loaded

    from specivo.core.plugin_manager import bootstrap

    bootstrap()
    _worker_plugins_loaded = True


@worker_init.connect
def _bootstrap_worker(**_kwargs) -> None:
    """Load plugins in the main worker before starting its pool."""
    if MEDIA_WORKER:
        return
    _load_worker_plugins()
    _register_channels()
    _warn_about_app_url()


@worker_process_init.connect
def _bootstrap_worker_process(**_kwargs) -> None:
    """Install plugin and channel registries in a child that started with a fresh interpreter."""
    if not MEDIA_WORKER and not _worker_plugins_loaded:
        _load_worker_plugins()
        _register_channels()


def _register_channels() -> None:
    """Register the e-mail channel: the worker renders and queues notification mail."""
    from specivo.services.channels.registry import register_core_channels

    register_core_channels()


def _warn_about_app_url() -> None:
    """Log once at worker start when ``APP_URL`` is local: emails sent from here carry its links."""
    import logging

    try:
        from specivo.core.app_url import log_app_url_warning
        from specivo.core.config import get_settings

        log_app_url_warning(get_settings(), component="worker")
    except Exception as exc:  # noqa: BLE001 - a start-up check must not stop the worker
        from specivo.core.error_text import describe_error

        logging.getLogger(__name__).warning("APP_URL check at worker start failed: %s", describe_error(exc))


# Eagerly import every task module so that @celery_app.task decorators
# run at worker startup. The worker entry point is
# ``celery -A specivo.tasks worker`` which only triggers import of this
# package's __init__; submodules must be imported here, or the worker
# starts with zero tasks registered and rejects every dispatched task
# with "Received unregistered task".
#
# Explicit imports preferred over autodiscover_tasks(...) — clearer and
# avoids autodiscover edge cases. partition_management is a pure helper
# (no @celery_app.task) and is imported on demand by cleanup, so it
# does not need a top-level import here.
from specivo.tasks import (  # noqa: E402, F401
    agent_sessions,
    ai_model_prices,
    ai_usage,
    audit_issue_ids,
    audit_throttle,
    cleanup,
    concepts,
    conversations,
    embeddings,
    entity_links,
    exchange_rates,
    external_images,
    glossary,
    inbound_mail,
    link_suggestions,
    media,
    meetings,
    notifications,
    project_purge,
    recurring,
    repositories,
    search,
    speech,
    valkey_memory,
    vector_storage,
    webhooks,
)
