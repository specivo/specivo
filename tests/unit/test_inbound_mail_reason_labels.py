"""The admin pages' readable names of incoming mail reasons and sizes."""

from __future__ import annotations

from specivo.models.inbound_mail import InboundReason
from specivo.web.inbound_mail_labels import REASON_LABELS, mail_size, reason_label


def test_every_reason_has_a_label_of_its_own() -> None:
    assert set(REASON_LABELS) == {reason.value for reason in InboundReason}
    labels = [str(label) for label in REASON_LABELS.values()]
    assert all(label.strip() for label in labels)
    assert len(set(labels)) == len(labels)  # two reasons never read the same


def test_a_code_without_a_label_shows_as_it_is() -> None:
    assert reason_label("token_invalid") == "Invalid reply address"
    assert reason_label("custom_handler_code") == "custom_handler_code"
    assert reason_label(None) == ""


def test_sizes_use_the_units_of_the_storage_settings() -> None:
    mb = 1024 * 1024
    assert mail_size(512 * mb) == "512 MB"  # a 512 MB share reads as the setting says, not 536.9 MB
    assert mail_size(10240 * mb) == "10 GB"
    assert mail_size(356) == "356 bytes"
    assert mail_size(1536) == "1.5 KB"
    assert mail_size(int(1.25 * mb)) == "1.2 MB"
    assert mail_size(0) == "0 bytes"
    assert mail_size(None) == "0 bytes"
