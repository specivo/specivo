"""Celery task: warn when Valkey's memory passes its threshold (:mod:`specivo.core.valkey_memory`)."""

from __future__ import annotations

from specivo.tasks import celery_app
from specivo.tasks._async import run_async

#: How often beat runs the check; mirrored as a literal in ``specivo/tasks/__init__.py``.
CHECK_INTERVAL_SECONDS = 300


@celery_app.task(ignore_result=True, soft_time_limit=30, time_limit=40)
def check_valkey_memory() -> int | None:
    """Log a warning while Valkey uses more memory than ``VALKEY_MEMORY_WARN_MB``; the bytes used, or None."""
    from specivo.core.config import get_settings
    from specivo.core.valkey_memory import check_valkey_memory as check

    memory = run_async(check(get_settings().valkey_memory_warn_mb))
    return None if memory is None else memory.used
