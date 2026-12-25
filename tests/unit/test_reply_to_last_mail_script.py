"""The dev script ``scripts/dev/reply_to_last_mail.py``: building the reply, reading the catcher, redaction."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from types import ModuleType

import httpx
import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev" / "reply_to_last_mail.py"
TOKEN = "a" * 20 + "b2c3d4e5f6g7" + "h" * 13
REPLY_TO = f"specivo+{TOKEN}@example.com"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("reply_to_last_mail", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


script = _load()


def _notification(*, reply_to: str | None = REPLY_TO, references: str | None = "<thread-0@example.com>") -> bytes:
    message = EmailMessage()
    message["From"] = "Specivo <specivo@example.com>"
    message["To"] = "Alex Doe <alex@example.com>"
    if reply_to is not None:
        message["Reply-To"] = reply_to
    message["Subject"] = "[ACME-1] Login page"
    message["Date"] = format_datetime(datetime(2026, 12, 1, 9, 30, tzinfo=UTC))
    message["Message-ID"] = "<specivo.1.a1b2@example.com>"
    if references is not None:
        message["References"] = references
    message.set_content("Sam commented:\n\nPlease check the login page.\n")
    return message.as_bytes()


class TestBuildReply:
    def test_the_reply_goes_to_reply_to_threaded_under_the_notification(self) -> None:
        reply = script.build_reply(_notification(), body="Fixed, thanks.")
        assert reply["To"] == REPLY_TO
        assert reply["From"] == "alex@example.com"
        assert reply["Subject"] == "Re: [ACME-1] Login page"
        assert reply["In-Reply-To"] == "<specivo.1.a1b2@example.com>"
        assert reply["References"] == "<thread-0@example.com> <specivo.1.a1b2@example.com>"
        assert reply["Message-ID"].endswith("@example.com>")
        text = reply.get_content()
        assert text.startswith("Fixed, thanks.\n")
        assert "> Please check the login page." in text

    def test_the_sender_and_the_quote_can_be_chosen(self) -> None:
        reply = script.build_reply(_notification(references=None), body="Hi", sender="sam@example.com", quote=False)
        assert reply["From"] == "sam@example.com"
        assert reply["References"] == "<specivo.1.a1b2@example.com>"
        assert reply.get_content() == "Hi\n"

    def test_a_subject_already_starting_with_re_keeps_one_prefix(self) -> None:
        raw = _notification().replace(b"Subject: [ACME-1]", b"Subject: Re: [ACME-1]")
        assert script.build_reply(raw, body="x")["Subject"] == "Re: [ACME-1] Login page"

    def test_a_notification_without_reply_to_is_refused(self) -> None:
        with pytest.raises(script.ScriptError, match="Reply-To"):
            script.build_reply(_notification(reply_to=None), body="x")


class TestRedaction:
    def test_the_token_the_reply_address_and_the_secret_are_hidden(self) -> None:
        reply = script.build_reply(_notification(references=f"<specivo-reply.{TOKEN}@example.com>"), body="x")
        shown = script.redact(reply.as_string(), ("s3cret-value", script.reply_address(reply)))
        assert TOKEN not in shown
        assert "To: ***" in shown
        assert "<specivo-reply.***@example.com>" in shown
        assert script.redact("Bearer s3cret-value", ("s3cret-value",)) == "Bearer ***"

    def test_the_source_url_token_is_hidden(self) -> None:
        url = "http://localhost:8030/api/v1/mail/inbound/AbCdEf0123456789_-AbCdEf0123456789/"
        assert script.redact(url) == "http://localhost:8030/api/v1/mail/inbound/***/"


def _catcher(routes: dict[str, httpx.Response]) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        return routes.get(request.url.path, httpx.Response(404))

    return httpx.Client(transport=httpx.MockTransport(handle))


class TestCatcher:
    def test_mailhog_gives_the_newest_message_with_reply_to(self) -> None:
        items = [
            {"Raw": {"Data": "From: a@example.com\r\nSubject: no reply-to\r\n\r\nx"}},
            {"Raw": {"Data": _notification().decode()}},
        ]
        client = _catcher({"/api/v2/messages": httpx.Response(200, content=json.dumps({"items": items}))})
        raw = script.newest_notification(client, "http://catcher.example.com:8025/")
        assert b"Reply-To: " + REPLY_TO.encode() in raw

    def test_mailpit_is_used_when_the_mailhog_api_is_missing(self) -> None:
        client = _catcher(
            {
                "/api/v1/messages": httpx.Response(200, json={"messages": [{"ID": "m1"}]}),
                "/api/v1/message/m1/raw": httpx.Response(200, content=_notification()),
            }
        )
        assert script.newest_notification(client, "http://catcher.example.com:8025") == _notification()

    def test_no_notification_is_an_error(self) -> None:
        client = _catcher({"/api/v2/messages": httpx.Response(200, json={"items": []})})
        with pytest.raises(script.ScriptError, match="no caught message"):
            script.newest_notification(client, "http://catcher.example.com:8025")

    def test_the_post_is_rfc822_with_the_bearer_secret_and_the_envelope(self) -> None:
        seen: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"status": "accepted"})

        reply = script.build_reply(_notification(), body="x")
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            response = script.post_reply(client, "http://localhost:8030/api/v1/mail/inbound/t/", "s3cret", reply)
        assert response.status_code == 202
        request = seen[0]
        assert request.headers["content-type"] == "message/rfc822"
        assert request.headers["authorization"] == "Bearer s3cret"
        assert request.headers["x-specivo-envelope-to"] == REPLY_TO
        assert request.headers["x-specivo-envelope-from"] == "alex@example.com"
        assert b"\r\nIn-Reply-To: <specivo.1.a1b2@example.com>\r\n" in request.content
