"""Extract synthetic replies in the formats seen from common mail clients."""

import random
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

import pytest

from specivo.core.locales import LANGUAGE_LABELS, get_available_locales
from specivo.services.inbound_mail.reply_text import QUOTE_PATTERNS, ReplyText, extract_reply
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS

pytestmark = pytest.mark.unit

CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "mail"
EXPECTED = sorted(CORPUS.glob("reply_*.expected.txt"))
TRUNCATED = {
    "reply_apple_mail",
    "reply_empty",
    "reply_gmail_html_only",
    "reply_gmail_plain",
    "reply_html_plain_quotes",
    "reply_ios_mail",
    "reply_notification",
    "reply_original_message",
    "reply_outlook_desktop",
    "reply_outlook_web",
    "reply_thunderbird",
}


@pytest.mark.parametrize("expected_path", EXPECTED, ids=lambda path: path.name.removesuffix(".expected.txt"))
def test_reply_fixture(expected_path: Path) -> None:
    stem = expected_path.name.removesuffix(".expected.txt")
    mail = BytesParser(policy=policy.default).parsebytes((CORPUS / f"{stem}.eml").read_bytes())
    expected = expected_path.read_text(encoding="utf-8").removesuffix("\n")
    truncated = stem in TRUNCATED or stem.startswith(("reply_quote_", "reply_outlook_"))
    assert extract_reply(mail) == ReplyText(expected, truncated_quote=truncated)


def test_quote_patterns_and_fixtures_cover_every_shipped_locale() -> None:
    for locale in set(get_available_locales()) | LANGUAGE_LABELS.keys():
        assert locale in QUOTE_PATTERNS
        assert (CORPUS / f"reply_quote_{locale}.eml").is_file()
        assert (CORPUS / f"reply_outlook_{locale}.eml").is_file()


def test_maximum_text_is_enforced_after_quote_detection() -> None:
    mail = EmailMessage()
    mail.set_content("x" * (MAX_MARKDOWN_CHARS + 100) + "\n\n> Quoted text")
    assert extract_reply(mail) == ReplyText("x" * MAX_MARKDOWN_CHARS, truncated_quote=True)


def test_hostile_bytes_are_bounded_and_do_not_raise() -> None:
    rng = random.Random(323)
    for length in range(1, 200):
        body = rng.randbytes(length)
        raw = b"Content-Type: text/plain; charset=unknown-charset\r\n\r\n" + body
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        assert len(extract_reply(mail).text) <= len(body)


@pytest.mark.parametrize(
    "tail",
    [
        '<div id="appendonsend">Previous mail</div>',
        '<div id="divRplyFwdMsg">Previous mail</div>',
        '<div style="border-top:solid #E1E1E1 1.0pt"></div><p>Previous mail</p>',
        '<div style="BORDER: none; BORDER-TOP: solid #E1E1E1 1.0pt">Previous mail</div>',
    ],
)
def test_html_outlook_separators_mark_the_whole_tail(tail: str) -> None:
    mail = EmailMessage()
    mail.set_content(f"<p>Current reply</p>{tail}", subtype="html")
    assert extract_reply(mail) == ReplyText("Current reply", truncated_quote=True)


def test_inline_replies_keep_text_after_a_wrapped_introduction() -> None:
    mail = EmailMessage()
    body = (
        "On 25 Dec 2026,\nnotifications@example.org wrote:\n"
        "> Is the report ready?\nYes.\n> Can I share it?\nYes.\n-- \nTeam"
    )
    mail.set_content(body)
    assert extract_reply(mail) == ReplyText(body.split("\n-- ")[0], truncated_quote=False)


def test_named_plain_attachment_does_not_override_html_body() -> None:
    raw = (
        b"Content-Type: multipart/mixed; boundary=m\r\n\r\n"
        b"--m\r\nContent-Type: text/plain; name=notes.txt\r\n\r\nAn attachment.\r\n"
        b"--m\r\nContent-Type: text/html\r\n\r\n<p>The reply.</p>\r\n--m--\r\n"
    )
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    assert extract_reply(mail) == ReplyText("The reply.", truncated_quote=False)


def test_html_signature_below_quotes_is_not_an_inline_reply() -> None:
    mail = EmailMessage()
    mail.set_content("<p>Approved.</p><blockquote>Old mail.</blockquote><div>-- <br>Team</div>", subtype="html")
    assert extract_reply(mail) == ReplyText("Approved.", truncated_quote=True)


def test_related_body_ignores_non_root_text_resources() -> None:
    raw = (
        b'Content-Type: multipart/related; boundary=m; start="<body@example.org>"\r\n\r\n'
        b"--m\r\nContent-Type: text/plain\r\nContent-ID: <resource@example.org>\r\n\r\nResource data.\r\n"
        b"--m\r\nContent-Type: text/html\r\nContent-ID: <body@example.org>\r\n\r\n<p>The reply.</p>\r\n--m--\r\n"
    )
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    assert extract_reply(mail) == ReplyText("The reply.", truncated_quote=False)
