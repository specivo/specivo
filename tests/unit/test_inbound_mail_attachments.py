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
            ["report.pdf", "notes.txt", "attachment", "inline.txt"],
            [
                ("page.html", "unsupported_type"),
                ("logo.png", "inline"),
                ("signature.asc", "signature"),
                ("smime.p7s", "signature"),
                ("event.ics", "calendar"),
                ("forward.eml", "embedded_message"),
                ("winmail.dat", "tnef"),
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
        "reply_attachments_mixed": ["application/pdf", "text/plain", "application/octet-stream", "text/plain"],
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


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("rep\x00ort.pdf", "report.pdf"),
        ("line\r\nbreak.pdf", "linebreak.pdf"),
        ("../report.pdf", "report.pdf"),
        (r"folder\report.pdf", "report.pdf"),
        ("cafe\u0301\u202e.pdf", "café.pdf"),
        ("x" * 300 + ".pdf", "x" * 251 + ".pdf"),
        (None, "attachment"),
        ("\x00", "attachment"),
    ],
)
def test_filenames_are_safe_in_selected_and_skipped_parts(filename: str | None, expected: str) -> None:
    mail = EmailMessage()
    mail.set_content("Files follow.")
    for mime in ("pdf", "pgp-signature"):
        mail.add_attachment(b"", maintype="application", subtype=mime, filename="placeholder")
        part = list(mail.iter_attachments())[-1]
        part.get_filename = lambda name=filename: name
    kept, skipped = select_attachments(mail)
    assert [item.filename for item in kept] == [expected]
    assert [item.filename for item in skipped] == [expected]


def test_rfc2231_continuation_is_decoded_before_sanitizing() -> None:
    raw = (
        b"Content-Type: application/pdf\r\n"
        b"Content-Disposition: attachment; filename*0*=utf-8''..%2F; filename*1*=caf%C3%A9.pdf\r\n"
        b"\r\nSynthetic data."
    )
    kept, skipped = select_attachments(BytesParser(policy=policy.default).parsebytes(raw))
    assert not skipped
    assert [item.filename for item in kept] == ["café.pdf"]


def test_apple_mail_inline_pdf_is_selected() -> None:
    raw = b'Content-Type: application/pdf\r\nContent-Disposition: inline; filename="scan.pdf"\r\n\r\nSynthetic scan.'
    kept, skipped = select_attachments(BytesParser(policy=policy.default).parsebytes(raw))
    assert not skipped
    assert [item.filename for item in kept] == ["scan.pdf"]


def test_oversized_base64_is_skipped_without_decoding() -> None:
    mail = EmailMessage()
    mail.set_content("Files follow.")
    mail.add_attachment(b"x" * 5, maintype="application", subtype="pdf", filename="over.pdf")
    mail.add_attachment(b"x" * 4, maintype="application", subtype="pdf", filename="fits.pdf")
    with patch.object(EmailMessage, "get_payload", autospec=True, side_effect=EmailMessage.get_payload) as payload:
        kept, skipped = select_attachments(mail, max_file_size=4)
        assert all(not call.kwargs.get("decode", False) for call in payload.call_args_list)

    assert [item.filename for item in kept] == ["fits.pdf"]
    assert [(item.filename, item.reason) for item in skipped] == [("over.pdf", "too_large")]


@pytest.mark.parametrize(
    ("encoding", "payload"),
    [("quoted-printable", b"=41=42=\r\n=43=44"), ("8bit", b"ABCD")],
)
def test_attachment_with_exact_decoded_size_is_kept(encoding: str, payload: bytes) -> None:
    raw = (
        b"Content-Type: application/pdf\r\n"
        b"Content-Disposition: attachment; filename=report.pdf\r\n"
        + f"Content-Transfer-Encoding: {encoding}\r\n\r\n".encode()
        + payload
    )
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    kept, skipped = select_attachments(mail, max_file_size=4)
    assert not skipped
    with kept[0].open() as content:
        assert content.read() == b"ABCD"


def test_service_refusals_do_not_consume_file_slots() -> None:
    mail = EmailMessage()
    mail.set_content("Files follow.")
    for i in range(20):
        mail.add_attachment(b"", maintype="text", subtype="html", filename=f"blocked-{i}.html")
    for i in range(21):
        mail.add_attachment(b"", maintype="application", subtype="pdf", filename=f"accepted-{i}.pdf")
    kept, skipped = select_attachments(mail)
    assert [item.filename for item in kept] == [f"accepted-{i}.pdf" for i in range(20)]
    assert [item.reason for item in skipped] == ["unsupported_type"] * 20 + ["file_limit"]
