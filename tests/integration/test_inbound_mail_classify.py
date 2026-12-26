"""Classification and authentication results through the pipeline, against the database.

One test per class: a message that is not ``normal`` is stored with its class
and ends ``ignored``, and a registered handler that would claim anything never
sees it. A ``normal`` message reaches the handler with its envelope and its
trusted authentication results, which are also stored on the row.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from specivo.core import mail_headers
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.services.inbound_mail.registry import Claim, Outcome
from specivo.services.inbound_mail.settings import AUTHSERV_IDS_KEY, REPLY_ADDRESS_TEMPLATE_KEY
from specivo.services.settings_service import SettingsService
from specivo.testing.inbound_mail import build_message, enable_mail_in, ingest, registered_handlers, run_pipeline

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mail"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class ClaimEverything:
    """A handler that claims every message it is offered, as a reply handler with a valid token would."""

    key = "test_claim_all"
    priority = 1

    def __init__(self) -> None:
        self.claimed: list[int] = []
        self.mails: list = []

    def claim(self, mail, message):
        self.claimed.append(message.id)
        return Claim({})

    async def process(self, session, mail, message, claim):
        self.mails.append(mail)
        return Outcome(status="processed", trust_level="test_level")


async def _row(db_session, message_id: int) -> InboundMessage:
    row = await db_session.get(InboundMessage, message_id, populate_existing=True)
    assert row is not None
    return row


async def _settings(db_session, values: dict[str, str]) -> None:
    await SettingsService().set_many(db_session, values)
    await db_session.commit()


def _own_notification() -> bytes:
    headers = mail_headers.notification_headers(
        issue_id=3, issue_key="ACME-3", project_key="ACME", event_type="comment"
    )
    message = mail_headers.build_message(
        from_addr="Specivo <tracker@example.com>",
        to_addr="alex@example.com",
        subject="[ACME-3] Login page",
        body_plain="A new comment.",
        headers=headers,
    )
    return message.as_bytes()


async def _run(db_session, raw: bytes, *, envelope_from: str | None = None):
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, raw, envelope_from=envelope_from)
    handler = ClaimEverything()
    with registered_handlers(handler):
        result = await run_pipeline(db_session, accepted.message_id)
    return result, await _row(db_session, accepted.message_id), handler


@pytest.mark.parametrize(
    ("raw", "envelope_from", "kind", "signal"),
    [
        pytest.param(_own_notification, None, "loop", "x_specivo_loop", id="loop_own_notification"),
        pytest.param(lambda: _fixture("auto_dsn_bounce.eml"), None, "bounce", "multipart_report", id="bounce"),
        pytest.param(build_message, "<>", "bounce", "null_envelope_sender", id="bounce_null_sender"),
        pytest.param(lambda: _fixture("auto_out_of_office.eml"), None, "auto_reply", "auto_submitted", id="auto_reply"),
        pytest.param(lambda: _fixture("auto_mailing_list.eml"), None, "list", "precedence", id="list"),
        pytest.param(lambda: _fixture("auto_spam_flag.eml"), None, "spam", "x_spam_flag", id="spam"),
    ],
)
async def test_a_classified_message_never_reaches_a_handler(db_session, raw, envelope_from, kind, signal):
    result, row, handler = await _run(db_session, raw(), envelope_from=envelope_from)

    assert result is not None and (result.status, result.reason) == ("ignored", kind)
    assert (row.status, row.reason, row.classification, row.handler) == ("ignored", kind, kind, None)
    assert row.details == {"classified_by": signal}
    assert row.auth_results is None and row.notice_sent_at is None
    assert handler.claimed == [] and handler.mails == []


async def test_mail_from_a_configured_source_address_is_a_loop(db_session):
    db_session.add(
        MailSource(name="Support", kind="imap", config={"username": "support@example.com"}, token=os.urandom(8).hex())
    )
    await db_session.commit()
    _result, row, handler = await _run(db_session, build_message(from_addr="Support <Support@Example.com>"))
    assert (row.status, row.classification, row.details) == ("ignored", "loop", {"classified_by": "own_address"})
    assert handler.claimed == []


async def test_mail_from_a_reply_address_is_a_loop(db_session):
    await _settings(db_session, {REPLY_ADDRESS_TEMPLATE_KEY: "specivo+{token}@example.com"})
    _result, row, handler = await _run(db_session, build_message(from_addr="specivo+a1b2c3@example.com"))
    assert (row.classification, row.reason) == ("loop", "loop")
    assert handler.claimed == []


async def test_a_normal_message_reaches_the_handler_with_its_envelope_and_trusted_results(db_session):
    await _settings(db_session, {AUTHSERV_IDS_KEY: "mx.example.com"})
    raw = _fixture("hostile_auth_results_below.eml")
    await enable_mail_in(db_session)
    accepted = await ingest(db_session, raw, envelope_from="alex@example.com", envelope_to=["specivo+t@example.com"])
    handler = ClaimEverything()
    with registered_handlers(handler):
        result = await run_pipeline(db_session, accepted.message_id)

    assert result is not None and result.status == "processed"
    row = await _row(db_session, accepted.message_id)
    assert row.classification == "normal"
    assert row.auth_results == {
        "trusted": True,
        "authserv_id": "mx.example.com",
        "dmarc": "fail",
        "dkim": [],
        "spf": ["fail", "example.com"],
        "aligned_pass": False,
        "unreadable": False,
    }
    (mail,) = handler.mails
    assert (mail.envelope_from, mail.envelope_to) == ("alex@example.com", ("specivo+t@example.com",))
    assert mail.auth.trusted and mail.auth.dmarc == "fail"


async def test_without_configured_ids_the_results_are_untrusted(db_session):
    raw = _fixture("hostile_auth_results_foreign.eml")
    _result, row, handler = await _run(db_session, raw)
    assert row.auth_results is not None and row.auth_results["trusted"] is False
    assert row.auth_results["aligned_pass"] is False
    assert handler.mails[0].auth.trusted is False


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b"From: a@example.com\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
            + b"--b\r\nContent-Type: text/plain\r\n\r\nx\r\n" * 500
            + b"--b--\r\n",
            id="500_parts",
        ),
        pytest.param(b"From: a@example.com\r\nX-Huge: " + b"y" * (1024 * 1024) + b"\r\n\r\nBody.\r\n", id="1mb_header"),
    ],
)
async def test_hostile_input_is_rejected_as_unparseable_before_any_handler(db_session, raw):
    result, row, handler = await _run(db_session, raw)
    assert result is not None and (result.status, result.reason) == ("rejected", "unparseable")
    assert row.classification is None and handler.claimed == []
