"""Classification: what kind of mail a message is, decided before any handler sees it.

The pipeline calls :func:`classify` for every parsed message. Anything but
:attr:`MailClassification.NORMAL` (our own mail or a loop, a bounce, an
automatic reply, list mail, spam) is stored with its class and never reaches
a handler or triggers a notice.

The signals (``X-Specivo-Loop``, ``Auto-Submitted``, ``Precedence``,
``List-Id``, ``multipart/report``, the operator's spam flags, ...) are read
here by the classifier issue of the inbound mail work. Until then every
message is ``normal``; with no handler registered it still ends as
``ignored / unmatched``.
"""

from __future__ import annotations

from specivo.models.inbound_mail import MailClassification
from specivo.services.inbound_mail.parsing import ParsedMail


def classify(mail: ParsedMail, *, envelope_from: str | None) -> MailClassification:  # noqa: ARG001 - filled in by the classifier
    """The class of *mail*; *envelope_from* is the sender the source reported (``""`` for a null sender)."""
    return MailClassification.NORMAL
