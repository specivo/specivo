"""Readable names of incoming mail reason codes, shared by the message log, its filter and the detail page.

A reason a handler adds that has no name here is shown as its code.
"""

from __future__ import annotations

from specivo.core.i18n import LazyString
from specivo.core.i18n import gettext_lazy as _l
from specivo.models.inbound_mail import InboundReason

REASON_LABELS: dict[str, LazyString] = {
    InboundReason.TOKEN_MALFORMED: _l("Unreadable reply address"),
    InboundReason.TOKEN_INVALID: _l("Invalid reply address"),
    InboundReason.TOKEN_EXPIRED: _l("Expired reply address"),
    InboundReason.SENDER_MISMATCH: _l("Sender doesn't match"),
    InboundReason.AUTH_FAILED: _l("Sender check failed"),
    InboundReason.USER_INACTIVE: _l("Account not active"),
    InboundReason.FEATURE_OFF: _l("Replies switched off"),
    InboundReason.ISSUE_UNAVAILABLE: _l("Issue not available"),
    InboundReason.PERMISSION_DENIED: _l("No permission"),
    InboundReason.RATE_LIMITED: _l("Too many replies"),
    InboundReason.EMPTY_REPLY: _l("Empty reply"),
    InboundReason.INVALID_CONTENT: _l("Content not accepted"),
    InboundReason.DUPLICATE: _l("Already handled"),
    InboundReason.TOO_LARGE: _l("Too large"),
    InboundReason.UNPARSEABLE: _l("Could not be read"),
    InboundReason.RAW_MISSING: _l("Original message missing"),
    InboundReason.LOOP: _l("Mail loop"),
    InboundReason.BOUNCE: _l("Bounce"),
    InboundReason.AUTO_REPLY: _l("Automatic reply"),
    InboundReason.LIST: _l("Mailing list"),
    InboundReason.SPAM: _l("Spam"),
    InboundReason.UNMATCHED: _l("No handler"),
    InboundReason.HANDLER_ERROR: _l("Processing failed"),
    InboundReason.UNREADABLE: _l("Unreadable in the mailbox"),
    InboundReason.PIPELINE_ERROR: _l("System error"),
    InboundReason.MAX_ATTEMPTS: _l("Gave up after retries"),
}


def reason_label(code: str | None) -> str:
    """The name of reason *code* in the reader's language; an unknown code as it is, None as ''."""
    if not code:
        return ""
    label = REASON_LABELS.get(code)
    return str(label) if label is not None else code
