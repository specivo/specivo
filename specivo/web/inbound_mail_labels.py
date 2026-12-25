"""Readable names of incoming mail reason codes, shared by the message log, its filter and the detail page.

A reason a handler adds that has no name here is shown as its code. Sizes are shown in the
units of the storage settings.
"""

from __future__ import annotations

from specivo.core.i18n import LazyString
from specivo.core.i18n import gettext as _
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


_SIZE_UNITS = (_l("%(n)s KB"), _l("%(n)s MB"), _l("%(n)s GB"), _l("%(n)s TB"))


def mail_size(size: int | None) -> str:
    """*size* bytes in the units of ``MAIL_IN_STORAGE_QUOTA_MB`` and the storage shares (1 MB = 1024 KB).

    Jinja's ``filesizeformat`` counts 1 MB as 1,000,000 bytes, so a 512 MB share
    would read as 536.9 MB next to the setting that says 512.
    """
    value = float(size or 0)
    if value < 1024:
        return _("%(n)s bytes") % {"n": int(value)}
    for unit in _SIZE_UNITS:
        value /= 1024
        if value < 1024 or unit is _SIZE_UNITS[-1]:
            shown = f"{value:.0f}" if value >= 100 or value == int(value) else f"{value:.1f}"
            return str(unit) % {"n": shown}
    raise AssertionError("unreachable")
