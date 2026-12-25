"""Every incoming mail reason code has a readable name for the admin pages."""

from __future__ import annotations

from specivo.models.inbound_mail import InboundReason
from specivo.web.inbound_mail_labels import REASON_LABELS, reason_label


def test_every_reason_has_a_label_of_its_own() -> None:
    assert set(REASON_LABELS) == {reason.value for reason in InboundReason}
    labels = [str(label) for label in REASON_LABELS.values()]
    assert all(label.strip() for label in labels)
    assert len(set(labels)) == len(labels)  # two reasons never read the same


def test_a_code_without_a_label_shows_as_it_is() -> None:
    assert reason_label("token_invalid") == "Invalid reply address"
    assert reason_label("custom_handler_code") == "custom_handler_code"
    assert reason_label(None) == ""
