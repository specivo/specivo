"""Plug the meeting speech jobs into the speech package: its hand-off and its polling (registered on import).

- ``job.succeeded``, ``job.failed`` and ``job.cancelled`` go to the task
  ``take_speech_job_event`` (``job_runner.take_event``), from the webhook
  receiver and from the poll alike;
- the poll reads the meeting jobs the service runs (``job_runner.open_jobs``);
- a purge of a redaction ends the meeting's waiting transcripts
  (``pending_imports.end_purged``), which hold the purged words.

Imported by ``conversation_ports.install`` (the API) and ``specivo.tasks.speech``
(the workers), so both the receiver and the poll know where an end goes.
"""

from __future__ import annotations

from specivo.conversations import api as conversations
from specivo.services.speech import handoff, pending_imports, polling
from specivo.services.speech.job_runner import EVENT_TASK, open_jobs


def install() -> None:
    """Register the handler and the open jobs source (idempotent)."""
    for event_type in handoff.JOB_EVENTS:
        handoff.register_handler(event_type, EVENT_TASK)
    polling.register_open_jobs_source(open_jobs)
    conversations.register_purged(pending_imports.end_purged)


install()
