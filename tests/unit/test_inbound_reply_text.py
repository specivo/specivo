"""Extract synthetic replies in the formats seen from common mail clients."""

import gettext
import random
import signal
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

import pytest

from specivo.core import i18n
from specivo.core.locales import LANGUAGE_LABELS, get_available_locales
from specivo.services.inbound_mail.reply_text import QUOTE_PATTERNS, ReplyText, extract_reply
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS
from specivo.services.markdown_service import render_wiki_markdown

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
    kwargs = {"issue_key": "DEMO-24", "issue_subject": "Review the report"} if stem == "reply_notification" else {}
    assert extract_reply(mail, **kwargs) == ReplyText(expected, truncated_quote=truncated)


def test_quote_patterns_and_fixtures_cover_every_shipped_locale() -> None:
    for locale in set(get_available_locales()) | LANGUAGE_LABELS.keys():
        assert locale in QUOTE_PATTERNS
        assert (CORPUS / f"reply_quote_{locale}.eml").is_file()
        assert (CORPUS / f"reply_outlook_{locale}.eml").is_file()


def test_maximum_text_is_enforced_after_quote_detection() -> None:
    mail = EmailMessage()
    mail.set_content("x" * (MAX_MARKDOWN_CHARS + 100) + "\n\n> Quoted text")
    assert extract_reply(mail) == ReplyText("x" * MAX_MARKDOWN_CHARS, truncated_quote=True, truncated=True)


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


@pytest.mark.parametrize(
    "body",
    [
        "[ACME-42] is also affected by this.\nPlease check both.",
        "On second thought, here is what I wrote:\n\nThe config must change.",
    ],
)
def test_user_prose_is_preserved(body: str) -> None:
    mail = EmailMessage()
    mail.set_content(body)
    assert extract_reply(mail).text == body
    assert extract_reply(mail, issue_key="ACME-42", issue_subject="Review the report").text == body


@pytest.mark.parametrize("leading", ["", "> ", ">> "])
def test_exact_notification_subject_cuts_the_tail(leading: str) -> None:
    mail = EmailMessage()
    mail.set_content(f"Current reply.\n\n{leading}[ACME-42] Review the report\n{leading}Previous mail.")
    assert extract_reply(mail, issue_key="ACME-42", issue_subject="Review the report") == ReplyText(
        "Current reply.", truncated_quote=True
    )


@pytest.mark.parametrize(
    ("charset", "payload"),
    [("punycode", b"bcher-kva" * 8000), ("unicode_escape", rb"\ud800"), ("utf-7", b"+ADw-script+AD4-")],
)
def test_non_mail_codecs_fall_back_to_utf8_within_time_limit(charset: str, payload: bytes) -> None:
    raw = f"Content-Type: text/plain; charset={charset}\r\n\r\n".encode() + payload

    def fail_on_timeout(*_: object) -> None:
        raise TimeoutError("Reply extraction exceeded one second")

    handler = signal.signal(signal.SIGALRM, fail_on_timeout)
    signal.setitimer(signal.ITIMER_REAL, 1)
    try:
        result = extract_reply(BytesParser(policy=policy.default).parsebytes(raw))
        assert ascii(result.text) == ascii(payload.decode())
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)


@pytest.mark.parametrize("leading", ["", "> "])
def test_thai_notification_footer_uses_recipient_catalog(monkeypatch: pytest.MonkeyPatch, leading: str) -> None:
    footer = "ตอบกลับอีเมลนี้เพื่อเพิ่มความคิดเห็น"

    class ThaiCatalog(gettext.NullTranslations):
        def gettext(self, message: str) -> str:
            return footer if message == "Reply to this e-mail to add a comment." else message

    monkeypatch.setitem(i18n._translations_cache, "th", ThaiCatalog())
    mail = EmailMessage()
    mail.set_content(f"Current reply.\n\n{leading}{footer}\n{leading}Previous mail.")
    assert extract_reply(mail) == ReplyText("Current reply.", truncated_quote=True)


def test_blank_plain_part_falls_back_to_html() -> None:
    mail = EmailMessage()
    mail.set_content(" \n\t")
    mail.add_alternative("<p>The reply.</p>", subtype="html")
    assert extract_reply(mail) == ReplyText("The reply.", truncated_quote=False)


def test_escaped_html_from_mail_remains_inert_in_rendered_comment() -> None:
    mail = EmailMessage()
    mail.set_content("<p>Example &lt;script&gt;ignored()&lt;/script&gt;.</p>", subtype="html")
    reply = extract_reply(mail)
    assert reply.text == "Example <script>ignored()</script>."
    rendered = render_wiki_markdown(reply.text)
    assert "<script" not in rendered
    assert "Example" in rendered


def test_bare_cr_preserves_line_boundaries() -> None:
    mail = BytesParser(policy=policy.default).parsebytes(b"Content-Type: text/plain\r\rFirst.\rSecond.\r> Old.")
    assert extract_reply(mail) == ReplyText("First.\nSecond.", truncated_quote=True)


def test_nul_is_removed_inside_html() -> None:
    mail = EmailMessage()
    mail.set_content("<p>Re\x00ply.</p><scr\x00ipt>Discard.</script>", subtype="html")
    assert extract_reply(mail) == ReplyText("Reply.", truncated_quote=False)


def test_html_scan_budget_caps_input_and_reports_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.services.inbound_mail import reply_text

    original = reply_text._html_body

    def checked(body: str) -> tuple[str, bool, bool]:
        assert len(body) <= 4 * MAX_MARKDOWN_CHARS
        return original(body)

    monkeypatch.setattr(reply_text, "_html_body", checked)
    mail = EmailMessage()
    mail.set_content("<p>" + "x" * (5 * MAX_MARKDOWN_CHARS) + "</p>", subtype="html")
    assert extract_reply(mail) == ReplyText("x" * MAX_MARKDOWN_CHARS, truncated_quote=False, truncated=True)
