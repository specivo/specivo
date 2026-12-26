"""The IMAP mail source without a database: settings, TLS choice, folder names, answers, errors, back-off."""

from __future__ import annotations

import contextlib
import imaplib
import socket
import ssl
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from specivo.services.inbound_mail.parsing import delivered_to
from specivo.services.inbound_mail.sources import imap_client, imap_wire
from specivo.services.inbound_mail.sources.imap import BACKOFF_AFTER, BACKOFF_MAX_SECONDS, next_poll_at
from specivo.services.inbound_mail.sources.imap_client import (
    ImapError,
    Mailbox,
    describe_failure,
    encode_folder,
    open_connection,
    resolve_address,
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

    def ssl_class(
        self,
        host: str,
        port: int,
        *,
        address: str,
        max_literal: int,
        ssl_context: ssl.SSLContext,
        timeout: float,
        command_seconds: float,
        lifetime: float | None = None,
    ) -> object:
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname
        self.calls.append(("IMAP4_SSL", (host, port, address, timeout)))
        return SimpleNamespace(capabilities=())

    def plain_class(
        self,
        host: str,
        port: int,
        *,
        address: str,
        max_literal: int,
        timeout: float,
        command_seconds: float,
        lifetime: float | None = None,
    ) -> object:
        self.calls.append(("IMAP4", (host, port, address, timeout)))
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
    monkeypatch.setattr(imap_client, "_TlsConnection", recorder.ssl_class)
    monkeypatch.setattr(imap_client, "_PlainConnection", recorder.plain_class)
    return recorder


def test_the_default_connects_with_tls(recorder: _Recorder) -> None:
    open_connection(imap_config(), 12.0, "8.8.4.4")
    assert recorder.calls == [("IMAP4_SSL", ("imap.example.com", 993, "8.8.4.4", 12.0))]


def test_starttls_upgrades_and_never_falls_back_to_plain_text(recorder: _Recorder) -> None:
    open_connection(imap_config(tls="starttls"), 5.0, "8.8.4.4")
    assert [c[0] for c in recorder.calls] == ["IMAP4", "STARTTLS"]

    recorder.calls.clear()
    recorder.starttls_error = _IMAP_ERROR("STARTTLS extension not supported by server.")
    with pytest.raises(_IMAP_ERROR):
        open_connection(imap_config(tls="starttls"), 5.0, "8.8.4.4")
    assert [c[0] for c in recorder.calls] == ["IMAP4", "STARTTLS", "LOGOUT"]


def test_plain_text_only_with_tls_none(recorder: _Recorder) -> None:
    open_connection(imap_config(tls="none"), 5.0, "8.8.4.4")
    assert recorder.calls == [("IMAP4", ("imap.example.com", 143, "8.8.4.4", 5.0))]


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------


def _mailbox(server: FakeServer) -> Mailbox:
    mailbox = Mailbox.open(imap_config(), PASSWORD, timeout=5.0, address="8.8.4.4", connect=server.connector())
    mailbox.select("INBOX")
    return mailbox


def test_uids_after_drops_the_highest_uid_that_star_always_matches() -> None:
    server = FakeServer()
    server.no_uidnext = True
    for n in range(3):
        server.add(f"Subject: {n}\r\n\r\nbody\r\n".encode())
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0, 50) == [1, 2, 3]
    assert mailbox.uids_after(3, 50) == []
    assert mailbox.uids_after(10, 50) == []


def test_uids_are_searched_in_windows_up_to_uidnext(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 10)
    server = FakeServer()
    for n in range(35):
        server.add(f"Subject: {n}\r\n\r\nbody\r\n".encode())
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0, 5) == [1, 2, 3, 4, 5]
    assert server.searches == 1, "one window held the batch"
    assert mailbox.uids_after(30, 50) == [31, 32, 33, 34, 35]
    assert [c for c in server.commands if "SEARCH" in c][-1] == "UID SEARCH UID 31:35 UNDELETED"


def test_a_sparse_uid_range_takes_few_searches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 10)
    server = FakeServer()
    server.folders["INBOX"].next_uid = 100_000
    server.add(b"Subject: late\r\n\r\nbody\r\n")
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0, 50) == [100_000]
    assert server.searches < 20


def test_deleted_messages_are_not_searched() -> None:
    server = FakeServer()
    server.add(b"Subject: a\r\n\r\nbody\r\n")
    server.add(b"Subject: b\r\n\r\nbody\r\n")
    server.message(1).flags.add("\\Deleted")
    assert _mailbox(server).uids_after(0, 50) == [2]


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
        Mailbox.open(imap_config(), "line\r\nA1 LOGOUT", timeout=5.0, address="8.8.4.4", connect=server.connector())
    assert not [c for c in server.commands if c.startswith(("AUTHENTICATE", "LOGIN"))]


def test_logindisabled_without_auth_plain_is_refused() -> None:
    server = FakeServer(capabilities=("IMAP4REV1", "LOGINDISABLED"))
    with pytest.raises(ImapError, match="LOGINDISABLED"):
        Mailbox.open(imap_config(), PASSWORD, timeout=5.0, address="8.8.4.4", connect=server.connector())


def test_a_username_is_sent_quoted_with_login() -> None:
    server = FakeServer(capabilities=("IMAP4REV1",))
    Mailbox.open(imap_config(), PASSWORD, timeout=5.0, address="8.8.4.4", connect=server.connector())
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


# ---------------------------------------------------------------------------
# Where the poller connects, and what it reads
# ---------------------------------------------------------------------------


@pytest.fixture
def public_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.core.config import get_settings

    monkeypatch.setattr(get_settings(), "mail_in_imap_allow_private_networks", False)


def _resolver(*addresses: str):
    async def resolve(host: str, port: int) -> list[str]:
        return list(addresses)

    return resolve


@pytest.mark.usefixtures("public_only")
@pytest.mark.parametrize(
    ("host", "addresses"),
    [
        ("127.0.0.1", ()),
        ("10.20.30.40", ()),
        ("imap.example.com", ("192.168.1.5",)),
        ("imap.example.com", ("8.8.4.4", "169.254.169.254")),
        ("imap.example.com", ("::ffff:127.0.0.1",)),
    ],
    ids=["loopback", "private-literal", "private-record", "one-bad-record", "mapped-loopback"],
)
async def test_a_host_that_is_or_resolves_to_a_private_address_is_refused(
    host: str, addresses: tuple[str, ...]
) -> None:
    with pytest.raises(ImapError) as refused:
        await resolve_address(imap_config(host=host), _resolver(*addresses))
    assert refused.value.reason == "blocked_address"
    assert "MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS" in str(refused.value)


@pytest.mark.usefixtures("public_only")
async def test_a_public_host_gives_the_checked_address_to_connect_to() -> None:
    assert await resolve_address(imap_config(), _resolver("8.8.4.4")) == "8.8.4.4"
    with pytest.raises(ImapError) as missing:
        await resolve_address(imap_config(), _resolver())
    assert missing.value.reason == "unresolvable"


async def test_an_internal_mail_server_needs_the_operator_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.core.config import get_settings

    monkeypatch.setattr(get_settings(), "mail_in_imap_allow_private_networks", True)
    assert await resolve_address(imap_config(host="10.20.30.40"), _resolver()) == "10.20.30.40"


def test_the_allow_private_networks_setting_is_off_by_default() -> None:
    from specivo.core.config import Settings

    assert Settings.model_fields["mail_in_imap_allow_private_networks"].default is False


class _OneShotServer:
    """A TCP server on 127.0.0.1 that sends *greeting* to the first client, then keeps the line open."""

    def __init__(self, greeting: bytes) -> None:
        import threading

        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, args=(greeting,), daemon=True)
        self.thread.start()

    def _serve(self, greeting: bytes) -> None:
        connection, _ = self.listener.accept()
        with connection:
            connection.sendall(greeting)
            connection.settimeout(2)
            with contextlib.suppress(OSError):
                line = connection.recv(1024)
                if greeting.startswith(b"* OK") and b"CAPABILITY" in line:
                    tag = line.split(b" ", 1)[0]
                    connection.sendall(b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK done\r\n")
                    connection.recv(1024)

    def close(self) -> None:
        self.listener.close()
        self.thread.join(timeout=3)


def test_the_connection_goes_to_the_checked_address_not_the_name() -> None:
    server = _OneShotServer(b"* OK IMAP4rev1 ready\r\n")
    try:
        # The name does not resolve; only the checked address is dialled.
        config = imap_config(host="imap.invalid", port=server.port, tls="none")
        connection = open_connection(config, 5.0, "127.0.0.1")
        connection.shutdown()  # type: ignore[attr-defined]
    finally:
        server.close()


def test_a_server_that_is_not_imap_is_reported_without_its_text() -> None:
    server = _OneShotServer(b"HTTP/1.1 400 Bad Request\r\nX-Internal: secret-internal-banner\r\n\r\n")
    try:
        with pytest.raises(ImapError) as refused:
            open_connection(imap_config(host="imap.example.com", port=server.port, tls="none"), 5.0, "127.0.0.1")
    finally:
        server.close()
    assert refused.value.reason == "not_imap"
    assert "secret-internal-banner" not in str(refused.value)
    assert "HTTP" not in describe_failure(refused.value, imap_config(), PASSWORD)


def test_tls_checks_the_certificate_against_the_host_name(monkeypatch: pytest.MonkeyPatch) -> None:
    dialled: list[tuple[str, int]] = []
    wrapped: list[str | None] = []
    sentinel = SimpleNamespace(settimeout=lambda value: None, do_handshake=lambda: None)

    def create_connection(address: tuple[str, int], timeout: float | None = None) -> object:
        dialled.append(address)
        return sentinel

    class _Context:
        def wrap_socket(self, sock: object, server_hostname: str | None = None, **kwargs: object) -> object:
            assert sock is sentinel
            assert kwargs == {"do_handshake_on_connect": False}  # the handshake runs under the watchdog
            wrapped.append(server_hostname)
            return sock

    monkeypatch.setattr(imap_client.socket, "create_connection", create_connection)
    connection = object.__new__(imap_client._TlsConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection.host, connection.port = "imap.example.com", 993
    connection.ssl_context = _Context()  # type: ignore[assignment]

    assert connection._create_socket(5.0) is sentinel
    assert dialled == [("8.8.4.4", 993)]
    assert wrapped == ["imap.example.com"]


def test_a_literal_past_the_cap_is_refused_before_it_is_read() -> None:
    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection.allow(1000)  # never more than the message cap
    connection._start_budget()
    with pytest.raises(imap_client.LiteralTooLargeError):
        connection.read(101)


def test_a_server_ignoring_the_range_is_caught_after_the_read() -> None:
    mailbox = Mailbox(_Answers([(b"1 (UID 4 BODY[HEADER] {300000}", b"h" * 300_000), b")"]))
    with pytest.raises(imap_client.LiteralTooLargeError):
        mailbox.fetch_header(4)


def test_fetches_ask_for_a_bounded_range() -> None:
    server = FakeServer()
    server.add(b"Subject: a\r\n\r\nbody\r\n")
    mailbox = _mailbox(server)
    mailbox.fetch(1)
    mailbox.fetch_header(1)
    limit = imap_client.literal_limit()
    assert f"UID FETCH 1 (BODY.PEEK[]<0.{limit}>)" in server.commands
    assert f"UID FETCH 1 (BODY.PEEK[HEADER]<0.{imap_client.HEADER_FETCH_MAX}>)" in server.commands


# ---------------------------------------------------------------------------
# What a hostile server can make one command cost (a real socket, real imaplib)
# ---------------------------------------------------------------------------


@pytest.fixture
def scripted():
    from tests.fixtures.imap_socket_server import ScriptedImapServer

    servers: list[ScriptedImapServer] = []

    def start(messages: dict[int, bytes]) -> ScriptedImapServer:
        server = ScriptedImapServer(messages)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def _open_real(
    port: int, *, timeout: float = 5.0, command_seconds: float | None = None, lifetime: float | None = None
) -> Mailbox:
    from tests.fixtures import imap_socket_server as wire

    config = imap_config(host="imap.example.com", port=port, tls="none", username=wire.USERNAME)
    mailbox = Mailbox.open(
        config,
        wire.PASSWORD,
        timeout=timeout,
        address="127.0.0.1",
        command_seconds=command_seconds,
        lifetime=lifetime,
    )
    mailbox.select("INBOX")
    return mailbox


_SMALL = b"Subject: small\r\nMessage-ID: <s@mail.example.com>\r\n\r\nbody\r\n"


def test_an_oversized_literal_is_refused_through_imaplib(scripted) -> None:
    server = scripted({1: _SMALL})
    server.huge.add(1)
    mailbox = _open_real(server.port)
    with pytest.raises(imap_client.LiteralTooLargeError):
        mailbox.fetch(1)


def test_many_short_lines_past_the_cap_end_the_command(scripted, monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.core.config import get_settings

    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    monkeypatch.setattr(imap_wire, "ANSWER_ALLOWANCE", 1024)
    server = scripted({1: _SMALL})
    server.flood.add(1)  # 3000 lines of 1 KB, each far under the cap
    mailbox = _open_real(server.port)
    with pytest.raises(imap_wire.AnswerFloodError):
        mailbox.fetch(1)


def test_a_server_dripping_bytes_meets_the_command_deadline(scripted) -> None:
    server = scripted({1: _SMALL})
    server.drip.add(1)  # one byte every 50 ms, each read well inside the socket timeout
    mailbox = _open_real(server.port, timeout=5.0, command_seconds=1.0)
    started = time.monotonic()
    with pytest.raises(imap_client.CommandDeadlineError):
        mailbox.fetch(1)
    assert time.monotonic() - started < 4


def test_a_stalled_server_meets_the_deadline_before_the_socket_timeout(scripted) -> None:
    server = scripted({1: _SMALL})
    server.drip.add(1)
    server.drip_delay = 30  # one byte, then a long silence
    mailbox = _open_real(server.port, timeout=10.0, command_seconds=1.0)
    started = time.monotonic()
    with pytest.raises(imap_client.CommandDeadlineError):
        mailbox.fetch(1)
    assert time.monotonic() - started < 4


def test_a_bounded_connection_reads_normal_answers(scripted) -> None:
    server = scripted({1: _SMALL, 2: _SMALL.replace(b"<s@", b"<t@")})
    mailbox = _open_real(server.port)
    assert mailbox.uids_after(0, 50) == [1, 2]
    assert mailbox.sizes([1, 2]) == {1: 900, 2: 900}
    assert mailbox.fetch(2) == _SMALL.replace(b"<s@", b"<t@")
    assert mailbox.fetch_header(1) == _SMALL.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
    mailbox.close()


def test_a_refused_login_never_carries_the_servers_text(scripted) -> None:
    from tests.fixtures import imap_socket_server as wire

    server = scripted({})
    config = imap_config(host="imap.example.com", port=server.port, tls="none", username=wire.USERNAME)
    with pytest.raises(ImapError) as refused:
        Mailbox.open(config, "Echoed secret 77", timeout=5.0, address="127.0.0.1")
    assert refused.value.reason == "login_failed"
    assert "Echoed secret" not in str(refused.value)


def test_the_password_is_cut_out_before_the_line_is_shortened() -> None:
    # The password straddles the place where the line is cut.
    prefix = "x" * (imap_client.ERROR_MAX - 30)
    error = ImapError(f"Login failed: {prefix}{PASSWORD}{PASSWORD} trailing text")
    text = describe_failure(error, imap_config(), PASSWORD)
    assert len(text) <= imap_client.ERROR_MAX
    for size in range(4, len(PASSWORD) + 1):
        assert PASSWORD[:size] not in text


@pytest.mark.usefixtures("public_only")
async def test_plain_text_is_refused_for_a_public_host() -> None:
    with pytest.raises(ImapError) as refused:
        await resolve_address(imap_config(tls="none"), _resolver("8.8.4.4"))
    assert refused.value.reason == "plain_text_public"


def test_a_non_ascii_password_without_auth_plain_is_a_config_error() -> None:
    server = FakeServer(capabilities=("IMAP4REV1",))

    def connect(config, timeout, address, *, command_seconds=None, lifetime=None):
        connection = server.connector()(config, timeout, address)

        def login(user: str, password: str):
            password.encode("ascii")
            return "OK", [b"ok"]

        connection.login = login  # type: ignore[method-assign]
        return connection

    with pytest.raises(ImapError) as refused:
        Mailbox.open(imap_config(), "Pässwort 1", timeout=5.0, address="8.8.4.4", connect=connect)
    assert refused.value.reason == "config"


# ---------------------------------------------------------------------------
# Values the server makes up: UIDNEXT, UIDVALIDITY, UIDs outside the range
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["uidnext", "uidvalidity"])
def test_a_uid_value_past_32_bits_is_refused(field: str) -> None:
    server = FakeServer()
    if field == "uidnext":
        server.uidnext_answer = 2**32
    else:
        server.folders["INBOX"].uidvalidity = 2**32
    mailbox = Mailbox.open(imap_config(), PASSWORD, timeout=5.0, address="8.8.4.4", connect=server.connector())
    with pytest.raises(ImapError, match="UID"):
        mailbox.select("INBOX")


def test_the_largest_32_bit_uidnext_is_accepted() -> None:
    server = FakeServer()
    server.uidnext_answer = 2**32 - 1
    mailbox = _mailbox(server)
    assert mailbox.uidnext == 2**32 - 1


def test_uids_outside_the_asked_window_neither_count_nor_keep_the_window_small(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 4)
    server = FakeServer()
    server.uidnext_answer = 2**32 - 1
    server.stray_uids = [2**32 - 1]  # answered for every window, never inside it
    server.search_limit = imap_client.MAX_SEARCHES
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0, 10) == []
    assert server.searches <= imap_client.MAX_SEARCHES


def test_the_search_stops_after_its_maximum_number_of_searches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 4)
    monkeypatch.setattr(imap_client, "MAX_SEARCHES", 3)
    server = FakeServer()
    server.uidnext_answer = 10**6
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0, 10) == []
    assert server.searches == 3
    assert mailbox.search_stopped == "searches"
    assert mailbox.empty_through == 4 + 8 + 16  # every UID up to here was searched and none is there


def test_the_search_stops_at_the_run_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 4)
    server = FakeServer()
    server.uidnext_answer = 10**6
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0, 10, seconds=0.0) == []
    assert server.searches == 0
    assert mailbox.search_stopped == "time"
    assert mailbox.empty_through is None


def test_a_search_that_finds_mail_reports_no_empty_range(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 4)
    server = FakeServer()
    server.add(b"Subject: one\r\n\r\nbody\r\n")
    mailbox = _mailbox(server)

    assert mailbox.uids_after(0, 10) == [1]
    assert (mailbox.search_stopped, mailbox.empty_through) == (None, None)


# ---------------------------------------------------------------------------
# STARTTLS: nothing read in plain text may outlive the upgrade
# ---------------------------------------------------------------------------


class _StartTlsServer:
    """Offers STARTTLS on 127.0.0.1; with *pipeline*, sends a forged CAPABILITY right after its OK."""

    def __init__(self, *, pipeline: bool) -> None:
        import threading

        self.pipeline = pipeline
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        connection, _ = self.listener.accept()
        with connection, contextlib.suppress(OSError):
            connection.settimeout(3)
            connection.sendall(b"* OK IMAP4rev1 ready\r\n")
            reader = connection.makefile("rb")
            while line := reader.readline():
                tag, _, command = line.strip().partition(b" ")
                if command.upper() == b"CAPABILITY":
                    connection.sendall(b"* CAPABILITY IMAP4rev1 STARTTLS LOGINDISABLED\r\n" + tag + b" OK done\r\n")
                elif command.upper() == b"STARTTLS":
                    forged = b"* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n" if self.pipeline else b""
                    connection.sendall(tag + b" OK begin TLS now\r\n" + forged)
                    reader.read(1)  # the client's TLS hello, or nothing
                    return
                else:
                    connection.sendall(tag + b" BAD unexpected\r\n")

    def close(self) -> None:
        self.listener.close()
        self.thread.join(timeout=5)


class _StopAtWrapError(Exception):
    pass


@pytest.fixture
def tls_wraps(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Records each TLS wrap (its server name) and stops there: the test servers speak no TLS."""
    wrapped: list[str | None] = []

    class _Context:
        def wrap_socket(self, sock: object, server_hostname: str | None = None, **kwargs: object) -> object:
            wrapped.append(server_hostname)
            raise _StopAtWrapError

    monkeypatch.setattr(imap_client.ssl, "create_default_context", _Context)
    return wrapped


def test_starttls_aborts_when_plain_text_follows_its_ok(tls_wraps: list[str | None]) -> None:
    server = _StartTlsServer(pipeline=True)
    try:
        config = imap_config(host="imap.example.com", port=server.port, tls="starttls")
        with pytest.raises(ImapError) as refused:
            open_connection(config, 5.0, "127.0.0.1")
    finally:
        server.close()
    assert refused.value.reason == "tls"
    assert tls_wraps == []  # never upgraded on top of the forged answer


def test_starttls_upgrades_with_the_host_name_when_nothing_follows_its_ok(tls_wraps: list[str | None]) -> None:
    server = _StartTlsServer(pipeline=False)
    try:
        config = imap_config(host="imap.example.com", port=server.port, tls="starttls")
        with pytest.raises(_StopAtWrapError):
            open_connection(config, 5.0, "127.0.0.1")
    finally:
        server.close()
    assert tls_wraps == ["imap.example.com"]


def test_starttls_drops_what_was_learnt_before_tls_and_asks_again() -> None:
    connection = object.__new__(imap_client._PlainConnection)
    sent: list[str] = []
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection.capabilities = ("IMAP4REV1", "STARTTLS")
    connection.untagged_responses = {"CAPABILITY": [b"IMAP4rev1 AUTH=PLAIN"]}
    connection._readbuf = [b""]
    connection._tls_established = False
    connection.debug = 0
    connection.host = "imap.example.com"
    connection.sock = socket.socket()

    def simple_command(name: str, *args: str) -> tuple[str, list[bytes]]:
        sent.append(name)
        if name == "CAPABILITY":
            assert connection.untagged_responses == {}, "a plain-text answer survived the upgrade"
            connection.untagged_responses["CAPABILITY"] = [b"IMAP4rev1 AUTH=PLAIN UIDPLUS"]
        return "OK", [b"done"]

    class _Context:
        def wrap_socket(self, sock: socket.socket, server_hostname: str | None = None, **kwargs: object) -> object:
            return SimpleNamespace(
                settimeout=sock.settimeout, do_handshake=lambda: None, makefile=sock.makefile, close=sock.close
            )

    connection._simple_command = simple_command  # type: ignore[method-assign]
    try:
        connection.starttls(ssl_context=_Context())  # type: ignore[arg-type]
    finally:
        connection.sock.close()
    assert sent == ["STARTTLS", "CAPABILITY"]
    assert connection.capabilities == ("IMAP4REV1", "AUTH=PLAIN", "UIDPLUS")


# ---------------------------------------------------------------------------
# Whole-connection bounds: kept answers, lifetime, logout, malformed answers
# ---------------------------------------------------------------------------


def test_unsolicited_answers_are_not_kept_from_one_command_to_the_next(scripted) -> None:
    server = scripted({1: _SMALL})
    server.junk_size = 4096  # an untagged literal nobody asked for, ahead of every answer
    mailbox = _open_real(server.port)
    for _ in range(5):
        mailbox.uids_after(0, 10)
    kept = mailbox._connection.untagged_responses.get("XJUNK", [])  # type: ignore[attr-defined]
    assert len([literal for literal in kept if isinstance(literal, tuple)]) <= 1  # the last command's only


def test_the_connection_lifetime_ends_a_command_with_time_left_on_its_own_deadline(scripted) -> None:
    server = scripted({1: _SMALL})
    server.drip.add(1)
    mailbox = _open_real(server.port, timeout=5.0, command_seconds=100.0, lifetime=1.0)
    started = time.monotonic()
    with pytest.raises(imap_client.CommandDeadlineError):
        mailbox.fetch(1)
    assert time.monotonic() - started < 4


def test_the_lifetime_watchdog_cuts_a_socket_stuck_outside_any_read(monkeypatch: pytest.MonkeyPatch) -> None:
    shut: list[int] = []

    class _Socket:
        def shutdown(self, how: int) -> None:
            shut.append(how)

        def settimeout(self, value: float | None) -> None:
            pass

    monkeypatch.setattr(imap_client.socket, "create_connection", lambda address, timeout=None: _Socket())
    connection = object.__new__(imap_client._PlainConnection)
    connection.port = 143
    connection._setup("8.8.4.4", 100, 5.0, 100.0, 0.05)
    connection._connect_socket(5.0)
    time.sleep(0.3)
    assert shut == [socket.SHUT_RDWR]
    assert connection.refusal == "lifetime"


def test_after_a_refusal_close_sends_no_logout(scripted) -> None:
    server = scripted({1: _SMALL})
    server.huge.add(1)
    mailbox = _open_real(server.port)
    with pytest.raises(imap_client.LiteralTooLargeError):
        mailbox.fetch(1)
    started = time.monotonic()
    mailbox.close()
    assert time.monotonic() - started < 1
    assert not [c for c in server.commands if c.upper().startswith(b"LOGOUT")]


def test_each_command_starts_with_the_full_socket_timeout() -> None:
    timeouts: list[float | None] = []
    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 7.0, 100.0)
    connection.sock = SimpleNamespace(settimeout=timeouts.append)  # type: ignore[assignment]
    connection._start_budget()
    assert timeouts == [7.0]


def test_a_second_literal_past_the_budget_is_refused_before_it_is_read() -> None:
    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection.allow(100)
    connection._start_budget()
    connection._readbuf = []
    connection._spent = 100 + imap_wire.ANSWER_ALLOWANCE - 10
    with pytest.raises(imap_wire.AnswerFloodError):
        connection.read(50)  # no socket: reading anything would fail differently


def test_a_uid_past_32_bits_from_an_open_ended_search_is_dropped() -> None:
    server = FakeServer()
    server.no_uidnext = True
    server.stray_uids = [2**40]
    mailbox = _mailbox(server)
    assert mailbox.uids_after(0, 10) == []


def test_a_huge_number_in_an_answer_is_no_size_not_a_crash() -> None:
    server = FakeServer()
    server.add(b"Subject: one\r\n\r\nbody\r\n")
    mailbox = _mailbox(server)
    mailbox._connection.uid = lambda *args: ("OK", [b"1 (UID 1 RFC822.SIZE " + b"9" * 5000 + b")"])  # type: ignore[method-assign]
    assert mailbox.sizes([1]) == {}  # no size: the fetch is bounded anyway


def test_a_uidnext_sent_as_a_literal_is_a_malformed_answer_not_a_crash() -> None:
    server = FakeServer()
    mailbox = Mailbox.open(imap_config(), PASSWORD, timeout=5.0, address="8.8.4.4", connect=server.connector())
    answer = mailbox._connection.response

    def response(code: str):
        return (code, [(b"UIDNEXT {2}", b"12")]) if code == "UIDNEXT" else answer(code)

    mailbox._connection.response = response  # type: ignore[method-assign]
    with pytest.raises(ImapError):
        mailbox.select("INBOX")


def test_an_answer_imaplib_cannot_parse_is_a_malformed_answer_not_a_crash() -> None:
    server = FakeServer()
    server.add(b"Subject: one\r\n\r\nbody\r\n")
    mailbox = _mailbox(server)

    def uid(*args: str):
        raise ValueError("Exceeds the limit (4300 digits) for integer string conversion")

    mailbox._connection.uid = uid  # type: ignore[method-assign]
    with pytest.raises(ImapError) as refused:
        mailbox.uids_after(0, 10)
    assert refused.value.reason == "imap_error"


def test_the_snapshot_repr_never_shows_the_password() -> None:
    from specivo.services.inbound_mail.sources.imap import _Snapshot

    snapshot = _Snapshot(1, imap_config(), PASSWORD, {})
    assert PASSWORD not in repr(snapshot)


# ---------------------------------------------------------------------------
# The lifetime on TLS sockets, failed wraps, READ-ONLY, what counts against a message
# ---------------------------------------------------------------------------


class _StalledTlsServer:
    """Starts a TLS handshake answer and then sends one byte at a time: no read ever times out.

    With *starttls*, it first offers and accepts STARTTLS in plain text.
    """

    def __init__(self, *, starttls: bool) -> None:
        import threading

        self.starttls = starttls
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        connection, _ = self.listener.accept()
        with connection, contextlib.suppress(OSError):
            connection.settimeout(8)
            if self.starttls:
                connection.sendall(b"* OK [CAPABILITY IMAP4rev1 STARTTLS] ready\r\n")
                reader = connection.makefile("rb")
                while line := reader.readline():
                    tag, _, command = line.strip().partition(b" ")
                    if command.upper() == b"STARTTLS":
                        connection.sendall(tag + b" OK begin TLS now\r\n")
                        break
                    connection.sendall(b"* CAPABILITY IMAP4rev1 STARTTLS\r\n" + tag + b" OK done\r\n")
            connection.recv(4096)  # the ClientHello
            stop = time.monotonic() + 6
            for byte in b"\x16\x03\x03\x3f\x00" + b"\x00" * 1000:  # a handshake record that never ends
                if time.monotonic() > stop:
                    return
                connection.sendall(bytes([byte]))
                time.sleep(0.1)

    def close(self) -> None:
        self.listener.close()
        self.thread.join(timeout=10)


@pytest.mark.parametrize("tls", ["tls", "starttls"])
def test_a_stalled_tls_handshake_ends_at_the_connection_lifetime(tls: str) -> None:
    server = _StalledTlsServer(starttls=tls == "starttls")
    config = imap_config(host="imap.example.com", port=server.port, tls=tls)
    started = time.monotonic()
    try:
        with pytest.raises((OSError, ImapError, _IMAP_ERROR)):
            open_connection(config, 5.0, "127.0.0.1", lifetime=1.0)
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert elapsed < 3


def test_a_failed_tls_wrap_stops_the_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Socket:
        def settimeout(self, value: float | None) -> None:
            pass

        def close(self) -> None:
            pass

    class _Context:
        def wrap_socket(self, sock: object, **kwargs: object) -> object:
            raise ssl.SSLError("handshake failed")

    monkeypatch.setattr(imap_client.socket, "create_connection", lambda address, timeout=None: _Socket())
    connection = object.__new__(imap_client._TlsConnection)
    connection.host, connection.port = "imap.example.com", 993
    connection._setup("8.8.4.4", 100, 5.0, 100.0, 60.0)
    connection.ssl_context = _Context()  # type: ignore[assignment]
    with pytest.raises(ssl.SSLError):
        connection._create_socket(5.0)
    watchdog = connection._watchdog
    assert watchdog is not None
    watchdog.join(timeout=1)
    assert not watchdog.is_alive()


def test_a_folder_that_turned_read_only_is_still_noticed() -> None:
    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection.untagged_responses = {"READ-ONLY": [b""]}
    connection.is_readonly = False
    connection.host = "imap.example.com"
    with pytest.raises(imaplib.IMAP4.readonly):
        connection._command("STORE", "1", "+FLAGS", "(\\Seen)")


def test_the_lifetime_running_out_is_its_own_refusal() -> None:
    from specivo.services.inbound_mail.sources import imap

    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection._expire()
    assert connection.refusal == "lifetime"
    mailbox = Mailbox(SimpleNamespace(capabilities=(), refusal="lifetime"))  # type: ignore[arg-type]
    with pytest.raises(imap_wire.LifetimeOverError) as refused:
        mailbox._refusal()
    assert not imap._counts_against_message(refused.value)
    assert imap._counts_against_message(imap_client.CommandDeadlineError("one command took too long"))


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (("NO", [b"Some messages could not be FETCHed"]), "imap_error"),
        (("NO", [b"[UNAVAILABLE] try again later"]), "server_busy"),
        (("NO", [b"[LIMIT] too many commands"]), "server_busy"),
        (("NO", [b"[TRYCREATE] no such folder"]), "imap_error"),
        (("BAD", [b"Error in IMAP command: unknown section"]), "bad_command"),
    ],
)
def test_a_refusal_says_whether_it_is_about_the_message(answer: tuple[str, list[bytes]], reason: str) -> None:
    with pytest.raises(ImapError) as refused:
        imap_client._ok(answer, "UID FETCH")
    assert refused.value.reason == reason


# ---------------------------------------------------------------------------
# Per-command budgets, refusals as imaplib raises them, redaction of encoded forms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("refusal", "reason"),
    [
        (b"BAD Error in IMAP command", "bad_command"),
        (b"BAD [SERVERBUG] internal error", "server_busy"),
        (b"NO [UNAVAILABLE] try later", "server_busy"),
        (b"NO Some messages could not be FETCHed", "imap_error"),
    ],
)
def test_a_refused_fetch_is_classified_as_imaplib_raises_it(scripted, refusal: bytes, reason: str) -> None:
    server = scripted({1: _SMALL})
    server.fetch_refusal = refusal
    mailbox = _open_real(server.port)
    with pytest.raises(ImapError) as refused:
        mailbox.fetch(1)
    assert refused.value.reason == reason


def test_a_command_other_than_the_body_fetch_gets_a_small_budget(scripted) -> None:
    server = scripted({1: _SMALL})
    server.select_flood = 300 * 1024  # far under the message cap, far over what SELECT needs
    from tests.fixtures import imap_socket_server as wire

    config = imap_config(host="imap.example.com", port=server.port, tls="none", username=wire.USERNAME)
    mailbox = Mailbox.open(config, wire.PASSWORD, timeout=5.0, address="127.0.0.1")
    with pytest.raises(imap_wire.AnswerFloodError):
        mailbox.select("INBOX")


def test_the_body_fetch_still_gets_the_message_cap(scripted) -> None:
    big = _SMALL.replace(b"body", b"b" * (300 * 1024))
    server = scripted({1: big})
    mailbox = _open_real(server.port)
    assert mailbox.fetch(1) == big


def test_too_many_untagged_lines_in_one_answer_end_the_command(scripted) -> None:
    server = scripted({1: _SMALL})
    server.many_untagged = 20_000  # 100 KB: inside the byte budget, far too many entries
    mailbox = _open_real(server.port)
    with pytest.raises(imap_wire.AnswerFloodError):
        mailbox.fetch(1)


def test_a_huge_uidvalidity_or_message_count_is_malformed_not_a_crash() -> None:
    server = FakeServer()
    mailbox = Mailbox.open(imap_config(), PASSWORD, timeout=5.0, address="8.8.4.4", connect=server.connector())
    answer = mailbox._connection.response

    def response(code: str):
        return (code, [b"9" * 5000]) if code == "UIDVALIDITY" else answer(code)

    mailbox._connection.response = response  # type: ignore[method-assign]
    with pytest.raises(ImapError):
        mailbox.select("INBOX")

    mailbox = Mailbox.open(imap_config(), PASSWORD, timeout=5.0, address="8.8.4.4", connect=server.connector())
    select = mailbox._connection.select
    mailbox._connection.select = lambda folder: (select(folder)[0], [b"9" * 5000])  # type: ignore[method-assign]
    with pytest.raises(ImapError):
        mailbox.select("INBOX")


def test_a_line_past_imaplibs_limit_ends_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imap_wire, "_MAXLINE", 10)
    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection._readbuf = [b"x" * 50 + b"\r\n"]
    with pytest.raises(imap_wire.AnswerFloodError):
        connection.readline()
    assert connection.refusal == "flood"


def test_the_password_is_cut_out_in_the_forms_it_is_sent_in() -> None:
    import base64 as b64

    password = 'Tide"pool\\42'
    config = imap_config()
    quoted = '"Tide\\"pool\\\\42"'
    plain = b64.b64encode(f"\0{config.username}\0{password}".encode()).decode()
    for echoed in (quoted, plain, 'Tide"pool\r\n\\42'):
        text = describe_failure(ImapError(f"NO you sent {echoed} which is wrong"), config, password)
        assert "pool" not in text, echoed
        assert plain not in text


def test_a_refused_starttls_never_shows_the_servers_text(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve() -> None:
        connection, _ = listener.accept()
        with connection, contextlib.suppress(OSError):
            connection.settimeout(3)
            connection.sendall(b"* OK [CAPABILITY IMAP4rev1 STARTTLS] ready\r\n")
            reader = connection.makefile("rb")
            while line := reader.readline():
                tag, _, command = line.strip().partition(b" ")
                if command.upper() == b"STARTTLS":
                    connection.sendall(tag + b" BAD evil-banner-text\r\n")
                else:
                    connection.sendall(b"* CAPABILITY IMAP4rev1 STARTTLS\r\n" + tag + b" OK done\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with pytest.raises(ImapError) as refused:
            open_connection(imap_config(host="imap.example.com", port=port, tls="starttls"), 5.0, "127.0.0.1")
    finally:
        listener.close()
        thread.join(timeout=5)
    assert refused.value.reason == "tls"
    assert "evil" not in str(refused.value)


def test_a_failed_handshake_closes_the_tls_socket() -> None:
    closed: list[bool] = []

    class _Tls:
        def settimeout(self, value: float | None) -> None:
            pass

        def do_handshake(self) -> None:
            raise ssl.SSLError("handshake failed")

        def close(self) -> None:
            closed.append(True)

    class _Context:
        def wrap_socket(self, sock: object, **kwargs: object) -> object:
            return _Tls()

    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection.host = "imap.example.com"
    with pytest.raises(ssl.SSLError):
        connection._wrap_tls(object(), _Context())  # type: ignore[arg-type]
    assert closed == [True]


def test_a_flood_is_not_a_message_too_large() -> None:
    from specivo.services.inbound_mail.sources import imap

    assert not issubclass(imap_wire.AnswerFloodError, imap_wire.LiteralTooLargeError)
    assert not imap._counts_against_message(imap_wire.AnswerFloodError("noise"))


def test_an_allowance_never_outlives_its_command() -> None:
    server = FakeServer()
    server.add(b"Subject: one\r\n\r\nbody\r\n")
    mailbox = _mailbox(server)
    allowed: list[int | None] = []
    mailbox._connection.allow = allowed.append  # type: ignore[attr-defined]

    def uid(*args: str):
        raise imaplib.IMAP4.error("command UID illegal in state AUTH")

    mailbox._connection.uid = uid  # type: ignore[method-assign]
    with pytest.raises(ImapError):
        mailbox.fetch(1)
    assert allowed[-1] is None


def test_a_dropped_link_during_starttls_is_a_network_failure_not_tls() -> None:
    connection = object.__new__(imap_client._PlainConnection)
    connection._setup("8.8.4.4", 100, 5.0, 100.0)
    connection.capabilities = ("IMAP4REV1", "STARTTLS")
    connection._tls_established = False

    def simple_command(name: str, *args: str):
        raise imaplib.IMAP4.abort("socket error: EOF")

    connection._simple_command = simple_command  # type: ignore[method-assign]
    with pytest.raises(imaplib.IMAP4.abort):
        connection.starttls()


def test_the_password_is_cut_out_of_a_bytes_repr() -> None:
    password = "Tide'pool\\42 ä"
    config = imap_config()
    echoed = repr(password.encode())[2:-1]
    text = describe_failure(ImapError(f"UID command error: BAD [b'{echoed}']"), config, password)
    assert "pool" not in text
