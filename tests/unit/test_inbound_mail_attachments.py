"""Attachment candidates expose metadata before decoding any payload."""

from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import pytest

from specivo.services.inbound_mail.attachments import select_attachments

pytestmark = pytest.mark.unit

CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "mail"


@pytest.mark.parametrize(
    ("stem", "kept_names", "skipped_items"),
    [
        (
            "reply_attachment_only",
            ["report.txt"],
            [],
        ),
        (
            "reply_attachments_mixed",
            ["report.pdf", "notes.txt", "page.html", None],
            [
                ("logo.png", "inline"),
                ("signature.asc", "signature"),
                ("smime.p7s", "signature"),
                ("event.ics", "calendar"),
                ("forward.eml", "embedded_message"),
                ("winmail.dat", "tnef"),
                ("inline.txt", "inline"),
            ],
        ),
    ],
)
def test_attachment_fixture(stem: str, kept_names: list[str | None], skipped_items: list[tuple[str, str]]) -> None:
    mail = BytesParser(policy=policy.default).parsebytes((CORPUS / f"{stem}.eml").read_bytes())
    with patch.object(EmailMessage, "get_payload", autospec=True, side_effect=EmailMessage.get_payload) as payload:
        kept, skipped = select_attachments(mail)
        assert all(not call.kwargs.get("decode", False) for call in payload.call_args_list)

    assert [attachment.filename for attachment in kept] == kept_names
    expected_types = {
        "reply_attachment_only": ["text/plain"],
        "reply_attachments_mixed": ["application/pdf", "text/plain", "text/html", "application/octet-stream"],
    }
    assert [attachment.content_type for attachment in kept] == expected_types[stem]
    assert [(attachment.filename, attachment.reason) for attachment in skipped] == skipped_items
    with kept[0].open() as content:
        assert content.read() == b"Synthetic report.\n"
    assert content.closed


def test_count_limit_does_not_consume_skipped_payloads() -> None:
    message = EmailMessage()
    message.set_content("Files follow.")
    for i in range(25):
        message.add_attachment(b"", maintype="application", subtype="octet-stream", filename=f"file-{i}.bin")
    kept, skipped = select_attachments(message)
    assert [item.filename for item in kept] == [f"file-{i}.bin" for i in range(20)]
    assert [(item.filename, item.reason) for item in skipped] == [
        (f"file-{i}.bin", "file_limit") for i in range(20, 25)
    ]


def test_malformed_content_transfer_encoding_is_tolerated() -> None:
    raw = (
        b"Content-Type: application/octet-stream\r\nContent-Disposition: attachment\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nSGVsbG8%"
    )
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    kept, skipped = select_attachments(parsed)
    assert not skipped
    with kept[0].open() as decoded:
        assert decoded.read() == b"Hello"
