"""The IMAP mail source without a database: settings, TLS choice, folder names, answers, errors, back-off."""

from __future__ import annotations

import imaplib
import socket
import ssl
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from specivo.services.inbound_mail.parsing import delivered_to
from specivo.services.inbound_mail.sources import imap_client
from specivo.services.inbound_mail.sources.imap import BACKOFF_AFTER, BACKOFF_MAX_SECONDS, next_poll_at
from specivo.services.inbound_mail.sources.imap_client import (
    ImapError,
    Mailbox,
    describe_failure,
    encode_folder,
    open_connection,
)
from tests.fixtures.inbound_mail_imap import PASSWORD, FakeServer, imap_config

pytestmark = pytest.mark.unit

#: Kept before a test swaps the imaplib classes for recorders.
_IMAP_ERROR = imaplib.IMAP4.error


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_tls_is_the_default_and_picks_the_port() -> None:
    assert imap_config().tls == "tls"
    assert imap_config().effective_port == 993
    assert imap_config(tls="starttls").effective_port == 143
    assert imap_config(tls="none").effective_port == 143
    assert imap_config(tls="none", port=10143).effective_port == 10143


@pytest.mark.parametrize(
    "overrides",
    [
        {"tls": "ssl"},
        {"tls": None},
        {"host": ""},
        {"host": "imap.example.com:993"},
        {"host": "user@imap.example.com"},
        {"port": 0},
        {"after_fetch": "move"},
        {"after_fetch": "move", "move_to": "INBOX"},
        {"move_to": "Archive"},
        {"folder": "  "},
        {"username": "a\nb"},
        {"unknown": 1},
    ],
)
def test_invalid_settings_are_refused(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        imap_config(**overrides)


def test_an_ip_address_host_is_accepted() -> None:
    assert imap_config(host="192.0.2.10").host == "192.0.2.10"
    assert imap_config(host="[2001:db8::1]").host == "2001:db8::1"


def test_only_a_new_destination_for_the_password_needs_it_again() -> None:
    base = imap_config()
    assert not imap_config(folder="Archive").needs_password_again(base)
    assert not imap_config(after_fetch="delete").needs_password_again(base)
    assert not imap_config(port=993).needs_password_again(base)
    assert imap_config(host="imap.other.example.com").needs_password_again(base)
    assert imap_config(port=10993).needs_password_again(base)
    assert imap_config(tls="none").needs_password_again(base)
    assert imap_config(username="someone@example.com").needs_password_again(base)


def test_the_cursor_key_names_the_mailbox_and_folder() -> None:
    assert imap_config().mailbox_key != imap_config(folder="Archive").mailbox_key
    assert imap_config().mailbox_key == imap_config(host="IMAP.example.com").mailbox_key


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("INBOX", '"INBOX"'),
        ("Sent Items", '"Sent Items"'),
        ("R&D", '"R&-D"'),
        ('A "quoted" \\ name', '"A \\"quoted\\" \\\\ name"'),
        ("กล่องจดหมาย", '"&DgEOJQ5IDi0OBw4IDhQOKw4hDjIOIg-"'),
        ("Archiv/Größe", '"Archiv/Gr&APYA3w-e"'),
    ],
)
def test_folder_names_are_quoted_modified_utf7(name: str, encoded: str) -> None:
    assert encode_folder(name) == encoded


# ---------------------------------------------------------------------------
# TLS: plain text only when chosen
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def ssl_class(self, host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: float) -> object:
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname
        self.calls.append(("IMAP4_SSL", (host, port, timeout)))
        return SimpleNamespace(capabilities=())

    def plain_class(self, host: str, port: int, *, timeout: float) -> object:
        self.calls.append(("IMAP4", (host, port, timeout)))
        recorder = self

        class _Plain:
            capabilities = ()

            def starttls(self, ssl_context: ssl.SSLContext) -> None:
                assert ssl_context.verify_mode == ssl.CERT_REQUIRED
                recorder.calls.append(("STARTTLS", None))
                if recorder.starttls_error is not None:
                    raise recorder.starttls_error

            def logout(self) -> None:
                recorder.calls.append(("LOGOUT", None))

        return _Plain()

    starttls_error: BaseException | None = None


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(imap_client.imaplib, "IMAP4_SSL", recorder.ssl_class)
    monkeypatch.setattr(imap_client.imaplib, "IMAP4", recorder.plain_class)
    return recorder


def test_the_default_connects_with_tls(recorder: _Recorder) -> None:
    open_connection(imap_config(), 12.0)
    assert recorder.calls == [("IMAP4_SSL", ("imap.example.com", 993, 12.0))]


def test_starttls_upgrades_and_never_falls_back_to_plain_text(recorder: _Recorder) -> None:
    open_connection(imap_config(tls="starttls"), 5.0)
    assert [c[0] for c in recorder.calls] == ["IMAP4", "STARTTLS"]

    recorder.calls.clear()
    recorder.starttls_error = _IMAP_ERROR("STARTTLS extension not supported by server.")
    with pytest.raises(_IMAP_ERROR):
        open_connection(imap_config(tls="starttls"), 5.0)
    assert [c[0] for c in recorder.calls] == ["IMAP4", "STARTTLS", "LOGOUT"]


def test_plain_text_only_with_tls_none(recorder: _Recorder) -> None:
    open_connection(imap_config(tls="none"), 5.0)
    assert recorder.calls == [("IMAP4", ("imap.example.com", 143, 5.0))]


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------


def _mailbox(server: FakeServer) -> Mailbox:
    mailbox = Mailbox.open(imap_config(), PASSWORD, timeout=5.0, connect=server.connector())
    mailbox.select("INBOX")
    return mailbox


def test_uids_after_drops_the_highest_uid_that_star_always_matches() -> None:
    server = FakeServer()
    for n in range(3):
        server.add(f"Subject: {n}\r\n\r\nbody\r\n".encode())
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0) == [1, 2, 3]
    assert mailbox.uids_after(3) == []
    assert mailbox.uids_after(10) == []


class _Answers:
    capabilities = ("IMAP4REV1", "AUTH=PLAIN")

    def __init__(self, data: list[object]) -> None:
        self.data = data

    def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
        return "OK", self.data


def test_sizes_read_either_item_order_and_skip_unsolicited_answers() -> None:
    mailbox = Mailbox(
        _Answers(
            [
                b"1 (UID 4 RFC822.SIZE 120)",
                b"2 (RFC822.SIZE 3400 UID 5)",
                b"3 (FLAGS (\\Seen))",
                None,
            ]
        )
    )
    assert mailbox.sizes([4, 5]) == {4: 120, 5: 3400}


def test_fetch_takes_the_literal_of_the_uid_asked_for() -> None:
    mailbox = Mailbox(
        _Answers(
            [
                (b"1 (UID 3 FLAGS (\\Seen) BODY[] {5}", b"other"),
                b")",
                (b"2 (UID 4 BODY[] {5}", b"wanted"),
                b")",
            ]
        )
    )
    assert mailbox.fetch(4) == b"wanted"
    assert Mailbox(_Answers([None])).fetch(4) is None


def test_a_refused_command_is_an_imap_error() -> None:
    class _No(_Answers):
        def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
            return "NO", [b"[TRYCREATE] No such folder"]

    with pytest.raises(ImapError, match="TRYCREATE"):
        Mailbox(_No([])).move(1, "Missing")


def test_a_password_with_a_line_break_is_never_sent() -> None:
    server = FakeServer()
    with pytest.raises(ImapError, match="control characters"):
        Mailbox.open(imap_config(), "line\r\nA1 LOGOUT", timeout=5.0, connect=server.connector())
    assert not [c for c in server.commands if c.startswith(("AUTHENTICATE", "LOGIN"))]


def test_logindisabled_without_auth_plain_is_refused() -> None:
    server = FakeServer(capabilities=("IMAP4REV1", "LOGINDISABLED"))
    with pytest.raises(ImapError, match="LOGINDISABLED"):
        Mailbox.open(imap_config(), PASSWORD, timeout=5.0, connect=server.connector())


def test_a_username_is_sent_quoted_with_login() -> None:
    server = FakeServer(capabilities=("IMAP4REV1",))
    Mailbox.open(imap_config(), PASSWORD, timeout=5.0, connect=server.connector())
    assert server.logins == 1


# ---------------------------------------------------------------------------
# Errors and back-off
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (socket.gaierror(8, "nodename nor servname provided"), "Host not found: imap.example.com:993"),
        (ConnectionResetError(54, "reset"), "Connection to imap.example.com:993 lost"),
        (ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number"), "TLS with imap.example.com:993 failed"),
        (imaplib.IMAP4.abort("socket error: EOF"), "ended the connection"),
        (imaplib.IMAP4.error("BAD command"), "IMAP error from imap.example.com:993"),
        (ValueError("x"), "Polling imap.example.com:993 failed: ValueError"),
    ],
)
def test_failures_read_as_one_line(error: BaseException, expected: str) -> None:
    text = describe_failure(error, imap_config(), PASSWORD)
    assert expected in text
    assert "\n" not in text


def test_the_password_is_cut_out_and_the_line_is_bounded() -> None:
    error = ImapError(f"Login failed: server said {PASSWORD} is wrong\r\n" + "x" * 2000)
    text = describe_failure(error, imap_config(), PASSWORD)
    assert PASSWORD not in text
    assert "***" in text
    assert len(text) <= imap_client.ERROR_MAX


def test_back_off_starts_after_repeated_failures_and_is_capped() -> None:
    polled = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)

    def source(failures: int) -> SimpleNamespace:
        return SimpleNamespace(consecutive_failures=failures, last_polled_at=polled)

    assert next_poll_at(source(BACKOFF_AFTER - 1)) is None
    first = next_poll_at(source(BACKOFF_AFTER))
    second = next_poll_at(source(BACKOFF_AFTER + 1))
    assert first is not None
    assert second is not None
    assert polled < first < second
    assert next_poll_at(source(BACKOFF_AFTER + 40)) == polled + timedelta(seconds=BACKOFF_MAX_SECONDS)


def test_delivered_to_reads_both_headers_once_each() -> None:
    raw = (
        b"Delivered-To: tracker+r1@example.com\r\nX-Original-To: tracker@example.com\r\n"
        b"Delivered-To: tracker+r1@example.com\r\nSubject: Hi\r\n\r\nBody\r\n"
    )
    assert delivered_to(raw) == ("tracker+r1@example.com", "tracker@example.com")
    assert delivered_to(b"\xff\xfe") == ()
