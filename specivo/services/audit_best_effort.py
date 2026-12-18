"""Audit writes that must never break the action they record.

An endpoint that has already decided (a sign-in refused or granted, a user
locked, a key revoked) records the decision in the security audit log. A
failure of that write must not change the decision: a refusal stays a
refusal, and an action that went through is not turned into an error. So the
write is wrapped in :func:`best_effort_audit`, which logs the failure and
carries on.

The log line names the action, the ids given as context and the error's class
(see :func:`specivo.core.error_text.describe_error`), never the error's text:
a database error quotes its statement's parameters, which can hold what a
person typed into a login form.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from specivo.core.error_text import describe_error

logger = logging.getLogger(__name__)


@contextmanager
def best_effort_audit(action: str, **context: int | str | None) -> Iterator[None]:
    """Run the audit write in the block; on failure log one WARNING and go on.

    *context* holds ids and fixed names that help find the failure (``user_id``,
    ``provider``). Never pass a password, token, key, session id or typed text.
    Works around ``await`` calls too: the block's exception reaches the handler.
    """
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - an audit write never breaks the action it records; logged below
        details = " ".join(f"{key}={value}" for key, value in context.items())
        logger.warning("security_audit.write_failed action=%s %s error=%s", action, details, describe_error(exc))
