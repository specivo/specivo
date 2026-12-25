"""Inbound mail classification and parsing of hostile input, without a database.

Table-driven over the fixture corpus ``tests/fixtures/mail/``: the
"Automatic mail" group (``auto_*.eml``) and the "Hostile input" group
(``hostile_*.eml``). The large hostile inputs (500 parts, nesting depth 50, a
1 MB header) are built here instead of being stored as files. Every fixture is
hand-written; none is real mail.
"""

from __future__ import annotations

import dataclasses
from email.message import EmailMessage
from pathlib import Path

import pytest

from specivo.core import mail_headers
from specivo.core.config import get_settings
from specivo.models.inbound_mail import MailClassification
from specivo.services.inbound_mail import bounded_parser
from specivo.services.inbound_mail.classify import (
    Classification,
    OwnMarks,
    classify,
    own_marks,
    reply_shapes,
)
from specivo.services.inbound_mail.parsing import ParsedMail, UnparseableMailError, parse_mail
from specivo.services.inbound_mail.settings import MailInSettings
from specivo.testing.inbound_mail import build_message

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mail"
TEMPLATE = "specivo+{token}@example.com"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _marks(**overrides) -> OwnMarks:
    marks = own_marks(MailInSettings(reply_address_template=TEMPLATE), ("support@example.com",))
    return dataclasses.replace(marks, **overrides) if overrides else marks


def _classify(raw: bytes, *, envelope_from: str | None = None, marks: OwnMarks | None = None) -> Classification:
    mail = dataclasses.replace(parse_mail(raw), envelope_from=envelope_from)
    return classify(mail, marks or _marks())


def _own_notification() -> bytes:
    headers = mail_headers.notification_headers(
        issue_id=7, issue_key="ACME-7", project_key="ACME", event_type="comment"
    )
    message = mail_headers.build_message(
        from_addr="Specivo <noreply@example.com>",
        to_addr="alex@example.com",
        subject="[ACME-7] Login page",
        body_plain="A new comment.",
        headers=headers,
    )
    return message.as_bytes()


# ---------------------------------------------------------------------------
# The corpus
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "kind", "signal"),
    [
        ("auto_out_of_office.eml", MailClassification.AUTO_REPLY, "auto_submitted"),
        ("auto_vacation_x_autoreply.eml", MailClassification.AUTO_REPLY, "x_autoreply"),
        ("auto_precedence_auto_reply.eml", MailClassification.AUTO_REPLY, "precedence"),
        ("auto_submitted_no.eml", MailClassification.NORMAL, None),
        ("auto_suppress_only.eml", MailClassification.NORMAL, None),
        ("auto_null_return_path.eml", MailClassification.BOUNCE, "null_return_path"),
        ("auto_postmaster_sender.eml", MailClassification.BOUNCE, "daemon_sender"),
        ("auto_failed_recipients.eml", MailClassification.BOUNCE, "x_failed_recipients"),
        ("auto_dsn_bounce.eml", MailClassification.BOUNCE, "multipart_report"),
        ("auto_mailing_list.eml", MailClassification.LIST, "precedence"),
        ("auto_list_unsubscribe_only.eml", MailClassification.LIST, "list_unsubscribe"),
        ("auto_precedence_bulk.eml", MailClassification.LIST, "precedence"),
        ("auto_spam_flag.eml", MailClassification.SPAM, "x_spam_flag"),
        ("hostile_wrong_charset.eml", MailClassification.NORMAL, None),
        ("hostile_two_from.eml", MailClassification.NORMAL, None),
        ("human_outlook_reply.eml", MailClassification.NORMAL, None),
        ("human_gmail_reply.eml", MailClassification.NORMAL, None),
    ],
)
def test_the_automatic_mail_corpus(fixture, kind, signal):
    assert _classify(_fixture(fixture)) == Classification(kind, signal)


def test_every_automatic_fixture_is_in_the_table():
    """A new ``auto_*.eml`` without an expectation would test nothing."""
    names = {p.name for p in FIXTURES.glob("auto_*.eml")}
    tested = {
        "auto_out_of_office.eml",
        "auto_vacation_x_autoreply.eml",
        "auto_precedence_auto_reply.eml",
        "auto_submitted_no.eml",
        "auto_suppress_only.eml",
        "auto_null_return_path.eml",
        "auto_postmaster_sender.eml",
        "auto_failed_recipients.eml",
        "auto_dsn_bounce.eml",
        "auto_mailing_list.eml",
        "auto_list_unsubscribe_only.eml",
        "auto_precedence_bulk.eml",
        "auto_spam_flag.eml",
    }
    assert names == tested


# ---------------------------------------------------------------------------
# Loops and our own mail
# ---------------------------------------------------------------------------


class TestLoop:
    def test_our_own_notification_sent_back_is_a_loop(self):
        assert _classify(_own_notification()) == Classification(MailClassification.LOOP, "x_specivo_loop")

    def test_our_message_id_alone_marks_a_loop(self):
        message_id = mail_headers.new_message_id(7, "comment")
        raw = build_message(message_id=message_id, from_addr="relay@example.org")
        assert _classify(raw) == Classification(MailClassification.LOOP, "own_message_id")

    def test_a_message_id_of_ours_at_another_domain_is_not_a_loop(self):
        raw = build_message(message_id="<specivo.7.comment." + "a" * 32 + "@other.example.org>")
        assert _classify(raw).is_normal

    def test_another_installations_loop_id_is_not_ours(self):
        raw = build_message(headers=[("X-Specivo-Loop", "0123456789abcdef")])
        assert mail_headers.instance_id() != "0123456789abcdef"
        assert _classify(raw).is_normal

    def test_mail_from_smtp_from_is_a_loop(self):
        _, smtp_from = mail_headers.parseaddr(get_settings().smtp_from)
        raw = build_message(from_addr=f"Tracker <{smtp_from.upper()}>")
        assert _classify(raw) == Classification(MailClassification.LOOP, "own_address")

    @pytest.mark.parametrize(
        "address",
        ["support@example.com", "specivo+abc123@example.com", "SPECIVO+XYZ@EXAMPLE.COM", "specivo@example.com"],
        ids=["source", "reply_address", "reply_address_case", "template_mailbox"],
    )
    def test_mail_from_one_of_our_addresses_is_a_loop(self, address):
        assert _classify(build_message(from_addr=address)) == Classification(MailClassification.LOOP, "own_address")

    def test_any_of_two_from_addresses_being_ours_is_a_loop(self):
        raw = build_message(from_addr="alex@example.com, support@example.com")
        assert _classify(raw).kind is MailClassification.LOOP

    def test_a_user_on_our_mail_domain_is_not_a_loop(self):
        raw = build_message(message_id="<0f1e2d3c@example.com>", from_addr="alex@example.com")
        assert _classify(raw, marks=_marks(message_id_domain="example.com")).is_normal

    def test_an_automatic_reply_is_not_reported_as_list_mail(self):
        raw = build_message(headers=[("Precedence", "bulk"), ("Auto-Submitted", "auto-replied")])
        assert _classify(raw) == Classification(MailClassification.AUTO_REPLY, "auto_submitted")

    def test_a_bounce_is_not_reported_as_an_automatic_reply(self):
        raw = build_message(headers=[("Auto-Submitted", "auto-replied"), ("X-Failed-Recipients", "a@example.org")])
        assert _classify(raw).kind is MailClassification.BOUNCE

    def test_the_loop_check_runs_before_everything_else(self):
        raw = build_message(from_addr="support@example.com", headers=[("Auto-Submitted", "auto-replied")])
        assert _classify(raw, envelope_from="").kind is MailClassification.LOOP


class TestReplyShapes:
    @pytest.mark.parametrize(
        ("template", "shapes"),
        [
            ("specivo+{token}@example.com", (("specivo+", "@example.com"),)),
            # No prefix: the shape would match every address of the domain, so it names none.
            ("{token}@reply.example.com", ()),
            ("Reply-{TOKEN}@Example.com", ()),
            ("no-placeholder@example.com", ()),
            ("{token}{token}@example.com", ()),
            ("specivo@{token}", ()),
            ("", ()),
        ],
    )
    def test_shapes(self, template, shapes):
        assert reply_shapes(template) == shapes

    def test_a_template_on_the_users_own_domain_does_not_drop_their_replies(self):
        marks = own_marks(MailInSettings(reply_address_template="{token}@example.com"))
        assert _classify(build_message(from_addr="alice@example.com"), marks=marks).is_normal


# ---------------------------------------------------------------------------
# Bounces, automatic replies, list mail, spam
# ---------------------------------------------------------------------------


class TestBounce:
    def test_a_null_envelope_sender_is_a_bounce(self):
        assert _classify(build_message(), envelope_from="") == Classification(
            MailClassification.BOUNCE, "null_envelope_sender"
        )

    def test_an_unknown_envelope_sender_is_not(self):
        assert _classify(build_message(), envelope_from=None).is_normal
        assert _classify(build_message(), envelope_from="alex@example.com").is_normal

    @pytest.mark.parametrize("value", ["<>", "< >", " <> "])
    def test_a_null_return_path_is_a_bounce(self, value):
        assert _classify(build_message(headers=[("Return-Path", value)])).kind is MailClassification.BOUNCE

    @pytest.mark.parametrize("sender", ["MAILER-DAEMON@example.org", "Postmaster <postmaster@example.org>"])
    def test_daemon_senders_are_bounces(self, sender):
        assert _classify(build_message(from_addr=sender)).kind is MailClassification.BOUNCE

    def test_a_daemon_word_elsewhere_in_the_address_is_not(self):
        assert _classify(build_message(from_addr="postmaster-team@example.org")).is_normal


class TestAutoReply:
    @pytest.mark.parametrize(
        "value",
        [
            "auto-replied",
            "auto-generated",
            "Auto-Replied",
            " auto-notified ",
            "auto-replied; owner-email=a@example.com",
        ],
    )
    def test_auto_submitted_other_than_no_is_automatic(self, value):
        assert _classify(build_message(headers=[("Auto-Submitted", value)])).kind is MailClassification.AUTO_REPLY

    @pytest.mark.parametrize("value", ["no", "No", "  NO  ", "no (a person wrote this)", "no; x=y", "(comment) no"])
    def test_auto_submitted_no_is_normal_in_any_spacing_or_case(self, value):
        assert _classify(build_message(headers=[("Auto-Submitted", value)])).is_normal

    def test_an_empty_auto_submitted_counts_as_automatic(self):
        raw = b"From: alex@example.com\r\nAuto-Submitted:\r\nSubject: x\r\n\r\nBody.\r\n"
        assert _classify(raw).kind is MailClassification.AUTO_REPLY

    def test_a_second_auto_submitted_that_is_not_no_wins(self):
        raw = build_message(headers=[("Auto-Submitted", "no"), ("Auto-Submitted", "auto-replied")])
        assert _classify(raw).kind is MailClassification.AUTO_REPLY

    @pytest.mark.parametrize("name", ["X-Autoreply", "X-Autorespond", "X-Autoreply-From", "X-Mail-Autoreply"])
    def test_vacation_headers_are_automatic(self, name):
        assert _classify(build_message(headers=[(name, "yes")])).kind is MailClassification.AUTO_REPLY

    def test_x_auto_response_suppress_alone_is_not_a_signal(self):
        raw = build_message(headers=[("X-Auto-Response-Suppress", "All")])
        assert _classify(raw).is_normal

    def test_subject_text_is_not_a_signal(self):
        assert _classify(build_message(subject="Out of office: back on Monday")).is_normal


class TestListAndSpam:
    @pytest.mark.parametrize("value", ["bulk", "junk", "list", " LIST "])
    def test_list_precedence(self, value):
        assert _classify(build_message(headers=[("Precedence", value)])).kind is MailClassification.LIST

    def test_list_id(self):
        raw = build_message(headers=[("List-Id", "<team.lists.example.org>")])
        assert _classify(raw) == Classification(MailClassification.LIST, "list_id")

    @pytest.mark.parametrize(
        ("header", "value", "spam"),
        [
            ("X-Spam-Flag", "YES", True),
            ("X-Spam-Flag", "no", False),
            ("X-Spam-Status", "Yes, score=9.1", True),
            ("X-Spam-Status", "No, score=0.1", False),
            ("X-Spam-Status", "Yesterday", False),
        ],
    )
    def test_the_operators_spam_flags(self, header, value, spam):
        result = _classify(build_message(headers=[(header, value)]))
        assert (result.kind is MailClassification.SPAM) is spam


# ---------------------------------------------------------------------------
# Hostile input: every case ends in a defined result
# ---------------------------------------------------------------------------


def _many_parts(count: int) -> bytes:
    parts = b"".join(b"--b\r\nContent-Type: text/plain\r\n\r\nx\r\n" for _ in range(count))
    return b"From: a@example.com\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n" + parts + b"--b--\r\n"


def _deep(depth: int) -> bytes:
    body = b"Content-Type: text/plain\r\n\r\nleaf\r\n"
    for level in range(depth):
        boundary = f"d{level}".encode()
        body = (
            (b"Content-Type: multipart/mixed; boundary=" + boundary + b"\r\n\r\n--" + boundary + b"\r\n" + body)
            + b"\r\n--"
            + boundary
            + b"--\r\n"
        )
    return b"From: a@example.com\r\nSubject: deep\r\n" + body


def _huge_header() -> bytes:
    return b"From: a@example.com\r\nX-Huge: " + b"y" * (1024 * 1024) + b"\r\nSubject: huge\r\n\r\nBody.\r\n"


def _many_small_headers() -> bytes:
    return b"From: a@example.com\r\n" + b"".join(b"X-Filler: " + b"y" * 1000 + b"\r\n" for _ in range(300)) + b"\r\n"


class TestHostileInput:
    @pytest.mark.parametrize(
        ("raw", "limit"),
        [
            (_many_parts(500), "too many parts"),
            (_deep(50), "nested too deep"),
            (_huge_header(), "header (too long|text too large)"),
            (_many_small_headers(), "header text too large"),
        ],
        ids=["500_parts", "depth_50", "1mb_header", "300kb_of_headers"],
    )
    def test_over_a_limit_is_unparseable(self, raw, limit):
        with pytest.raises(UnparseableMailError, match=limit):
            parse_mail(raw)

    def test_the_limits_are_the_documented_ones(self):
        assert (bounded_parser.PARTS_MAX, bounded_parser.PARTS_DEPTH_MAX) == (100, 10)
        assert bounded_parser.HEADER_BYTES_MAX == 256 * 1024

    def test_just_inside_the_limits_parses(self):
        assert parse_mail(_many_parts(bounded_parser.PARTS_MAX - 1)).content_type == "multipart/mixed"
        assert parse_mail(_deep(bounded_parser.PARTS_DEPTH_MAX - 1)).subject == "deep"

    @pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("hostile_*.eml")))
    def test_every_hostile_fixture_parses_and_classifies(self, name):
        mail = parse_mail(_fixture(name))
        assert isinstance(classify(mail, _marks()), Classification)
        for value in (mail.subject, mail.from_name, mail.from_address, mail.message_id, *mail.from_addresses):
            assert value is None or not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
        for _name, value in mail.headers.items:
            assert not any(ord(c) < 32 for c in value)

    def test_a_wrong_charset_label_keeps_the_raw_word(self):
        mail = parse_mail(_fixture("hostile_wrong_charset.eml"))
        assert mail.subject == "=?x-no-such-charset?q?caf=E9?="

    def test_an_encoded_subject_decodes(self):
        mail = parse_mail(_fixture("hostile_rfc2047_subject.eml"))
        # Adjacent encoded words join without the white space between them (RFC 2047, section 6.2).
        assert (mail.subject, mail.from_name) == ("สวัสดีcafé", "Somchai Wongsakul")

    def test_null_bytes_are_removed(self):
        mail = parse_mail(_fixture("hostile_null_bytes.eml"))
        assert "\x00" not in mail.subject and mail.subject.split() == ["null", "byte"]
        assert mail.from_address == "alex@example.com"
        assert mail.message_id == "null-1@mail.example.com"

    def test_an_encoded_line_break_cannot_inject_a_header(self):
        mail = parse_mail(_fixture("hostile_header_injection_subject.eml"))
        assert mail.subject == "Hello Bcc: victim@example.org"
        assert not mail.headers.has("Bcc")

    @pytest.mark.parametrize("name", ["hostile_two_from.eml", "hostile_two_from_headers.eml"])
    def test_two_from_addresses_leave_no_sender(self, name):
        mail = parse_mail(_fixture(name))
        assert mail.from_address is None and mail.from_name is None
        assert mail.from_addresses == ("alex@example.com", "mallory@example.net")

    @pytest.mark.parametrize(
        "from_lines",
        [
            b"From: alex@example.com\r\nFrom: alex@example.com\r\n",
            b"From: alex@example.com, garbage\r\n",
            b"From: alex@example.com, <>\r\n",
            b"From: alex@example.com,, \r\n",
            b"From: undisclosed\r\n",
        ],
        ids=["duplicate_headers", "one_malformed_entry", "one_empty_entry", "empty_entries", "no_address"],
    )
    def test_no_sender_unless_one_from_header_holds_exactly_one_address(self, from_lines):
        mail = parse_mail(from_lines + b"Subject: x\r\n\r\nBody.\r\n")
        assert mail.from_address is None and mail.from_name is None

    def test_one_from_header_with_one_address_is_the_sender(self):
        mail = parse_mail(b"From: Alex Doe <alex@example.com>\r\nSubject: x\r\n\r\nBody.\r\n")
        assert (mail.from_address, mail.from_name) == ("alex@example.com", "Alex Doe")

    def test_a_display_name_that_looks_like_an_address_is_only_a_name(self):
        mail = parse_mail(_fixture("hostile_display_name_address.eml"))
        assert (mail.from_address, mail.from_name) == ("mallory@example.net", "alex@example.com")


# ---------------------------------------------------------------------------
# What ParsedMail exposes
# ---------------------------------------------------------------------------


class TestParsedMailHeaders:
    def test_headers_in_order_with_presence_kept(self):
        raw = b"Received: one\r\nReceived: two\r\nX-Empty:\r\nFrom: a@example.com\r\n\r\nBody.\r\n"
        mail = parse_mail(raw)
        assert mail.headers.values("received") == ("one", "two")
        assert mail.headers.first("RECEIVED") == "one"
        assert mail.headers.has("X-Empty") and mail.headers.first("X-Empty") == ""
        assert not mail.headers.has("X-Missing") and mail.headers.first("X-Missing") is None

    def test_folded_values_are_one_line(self):
        raw = (
            b"From: a@example.com\r\n"
            b"Authentication-Results: mx.example.com;\r\n\tdkim=pass\r\n header.d=example.com\r\n\r\nx"
        )
        assert (
            parse_mail(raw).headers.first("Authentication-Results") == "mx.example.com; dkim=pass header.d=example.com"
        )

    def test_delivered_to_and_content_type(self):
        raw = build_message(headers=[("Delivered-To", "specivo+t1@example.com"), ("X-Original-To", "b@example.com")])
        mail = parse_mail(raw)
        assert mail.delivered_to == ("specivo+t1@example.com", "b@example.com")
        assert mail.content_type == "text/plain"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("Multipart/Report; report-type=delivery-status", "multipart/report"),
            ("garbage", "text/plain"),
            ("text/plain/extra", "text/plain"),
        ],
    )
    def test_the_content_type_is_read_from_the_raw_header(self, value, expected):
        message = EmailMessage()
        message["From"] = "a@example.com"
        message["Content-Type"] = value
        assert parse_mail(message.as_bytes()).content_type == expected

    def test_the_envelope_and_auth_default_to_unknown_and_untrusted(self):
        mail = parse_mail(build_message())
        assert isinstance(mail, ParsedMail)
        assert (mail.envelope_from, mail.envelope_to, mail.auth.trusted) == (None, (), False)
