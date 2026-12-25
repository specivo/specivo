"""The IMAP side of the IMAP mail source: a mailbox's settings, and a blocking client on ``imaplib``.

Everything here blocks (it is the standard library's ``imaplib``); the poller
(:mod:`.imap`) runs each call with ``asyncio.to_thread``. No network step
runs without a timeout (``MAIL_IN_IMAP_TIMEOUT_SECONDS``, on the socket: the
connect and every read and write).

- :class:`ImapConfig`: the settings kept in ``mail_sources.config`` (never
  the password, which is in ``mail_sources.secret``). TLS is required unless
  ``tls`` is set to ``none`` explicitly: ``tls`` (IMAPS, port 993) by
  default, or ``starttls`` (port 143), which fails when the server does not
  offer it, never falling back to plain text. Certificates are checked with
  the system's trust store and the host name.
- :func:`open_connection`: connects to the address the poller resolved and
  checked (:func:`resolve_address`: public addresses only unless
  ``MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS``), while TLS still checks the
  certificate against the configured host name. Every literal the server
  sends is bounded (:class:`LiteralTooLargeError` past it), whatever it
  announced.
- :class:`Mailbox`: one logged-in connection. It follows no referral. It reads
  with ``BODY.PEEK[]<0.N>``, a partial fetch of at most the size cap plus one
  byte, so fetching sets no flag and a message larger than announced is still
  recognised; the after-fetch action (``seen``, ``move``, ``delete``) is a
  step of its own, which the poller runs only after the message's row
  committed.
- :func:`describe_failure`: a failure as a reason code and one readable line
  for ``mail_sources.last_error``, never with the password and never with
  what a server that is not an IMAP server said.
"""

from __future__ import annotations

import base64
import imaplib
import re
import socket
import ssl
import time
from collections.abc import Callable, Iterable
from io import DEFAULT_BUFFER_SIZE
from typing import Any, Literal, NoReturn, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.core import net_safety
from specivo.core.config import get_settings

TlsMode = Literal["tls", "starttls", "none"]
AfterFetch = Literal["seen", "move", "delete"]

#: The longest ``last_error`` kept.
ERROR_MAX = 500
#: The longest folder name accepted.
FOLDER_MAX = 200
#: The most of a message's header block fetched (``BODY.PEEK[HEADER]<0.N>``).
HEADER_FETCH_MAX = 256 * 1024

_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[?[0-9A-Fa-f:.]{2,45}\]?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_UID = re.compile(rb"\bUID (\d+)")
_SIZE = re.compile(rb"\bRFC822\.SIZE (\d+)")


def _no_control(value: str, what: str) -> str:
    if _CONTROL.search(value):
        raise ValueError(f"{what} must not contain control characters")
    return value


class ImapConfig(BaseModel):
    """An IMAP source's settings (``mail_sources.config``). No secret: the password is kept apart."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = Field(min_length=1, max_length=253)
    #: None: 993 for ``tls``, 143 otherwise.
    port: int | None = Field(default=None, ge=1, le=65535)
    tls: TlsMode = "tls"
    username: str = Field(min_length=1, max_length=320)
    folder: str = Field(default="INBOX", min_length=1, max_length=FOLDER_MAX)
    after_fetch: AfterFetch = "seen"
    #: The folder a fetched message is moved to (``after_fetch: move`` only).
    move_to: str | None = Field(default=None, min_length=1, max_length=FOLDER_MAX)

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        value = value.strip()
        if not _HOST.fullmatch(value):
            raise ValueError("host must be a host name or an IP address, without a scheme, port or path")
        return value.strip("[]")

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        return _no_control(value, "username")

    @field_validator("folder", "move_to")
    @classmethod
    def _folder(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("a folder name must not be empty")
        return _no_control(value, "a folder name")

    @model_validator(mode="after")
    def _move_target(self) -> Self:
        if self.after_fetch == "move":
            if self.move_to is None:
                raise ValueError("after_fetch 'move' needs move_to, the folder to move fetched mail to")
            if self.move_to == self.folder:
                raise ValueError("move_to must be another folder than the one polled")
        elif self.move_to is not None:
            raise ValueError("move_to is only for after_fetch 'move'")
        return self

    @property
    def effective_port(self) -> int:
        """The port connected to."""
        if self.port is not None:
            return self.port
        return 993 if self.tls == "tls" else 143

    @property
    def mailbox_key(self) -> str:
        """Which mailbox and folder this is: a UID cursor kept for another one does not apply."""
        return f"{self.username}@{self.host.lower()}:{self.effective_port}/{self.folder}"

    def needs_password_again(self, other: ImapConfig) -> bool:
        """Whether moving from *other* to these settings would send the stored password somewhere new."""
        return (self.host.lower(), self.effective_port, self.tls, self.username) != (
            other.host.lower(),
            other.effective_port,
            other.tls,
            other.username,
        )


def encode_folder(name: str) -> str:
    """*name* as an IMAP mailbox argument: modified UTF-7 (RFC 3501, 5.1.3), quoted."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            data = "".join(pending).encode("utf-16-be")
            out.append("&" + base64.b64encode(data).decode("ascii").rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    encoded = "".join(out)
    return '"' + encoded.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class ImapError(Exception):
    """A step of the IMAP conversation failed; the message is readable and holds no secret."""

    def __init__(self, message: str, reason: str = "imap_error") -> None:
        super().__init__(message)
        #: Machine code of the failure (``describe_failure``).
        self.reason = reason


class LiteralTooLargeError(imaplib.IMAP4.abort):
    """The server sent (or announced) more than a command may get; the connection cannot go on."""


class CommandDeadlineError(imaplib.IMAP4.abort):
    """The server took longer than a command may take; the connection cannot go on."""


class ImapConnection(Protocol):
    """The part of ``imaplib.IMAP4`` the client uses (a test passes a stub)."""

    capabilities: tuple[str, ...]

    def authenticate(self, mechanism: str, authobject: Callable[[bytes], bytes | None]) -> tuple[str, Any]: ...
    def login(self, user: str, password: str) -> tuple[str, Any]: ...
    def capability(self) -> tuple[str, Any]: ...
    def select(self, mailbox: str = ..., readonly: bool = ...) -> tuple[str, Any]: ...
    def response(self, code: str) -> tuple[str, Any]: ...
    def uid(self, command: str, *args: str) -> tuple[str, Any]: ...
    def logout(self) -> tuple[str, Any]: ...


class Connector(Protocol):
    """Opens a connection to the checked address, TLS included (``tls`` or ``starttls``), not logged in yet."""

    def __call__(
        self, config: ImapConfig, timeout: float, address: str, *, command_seconds: float | None = None
    ) -> ImapConnection: ...


def literal_limit() -> int:
    """The largest literal accepted from a server: one byte past the message size cap."""
    return get_settings().mail_in_max_message_mb * 1024 * 1024 + 1


async def resolve_address(config: ImapConfig, resolver: net_safety.Resolver | None = None) -> str:
    """The address to connect to for *config*, checked right before the connect.

    Only public addresses, unless ``MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS`` is
    on (an internal mail server, a local Dovecot); then the host name itself.
    Raises :class:`ImapError` (``blocked_address`` or ``unresolvable``).
    """
    if get_settings().mail_in_imap_allow_private_networks:
        return config.host
    if config.tls == "none":
        raise ImapError(
            "Plain-text IMAP (tls 'none') is only for an internal mail server, with "
            "MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS=true; use tls or starttls",
            "plain_text_public",
        )
    try:
        addresses = await net_safety.resolve_public_addresses(config.host, config.effective_port, resolver)
    except net_safety.BlockedAddressError:
        raise ImapError(
            f"{config.host} is a private or reserved address; an internal mail server needs "
            "MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS=true",
            "blocked_address",
        ) from None
    except net_safety.UnresolvableHostError:
        raise ImapError(f"Host not found: {config.host}", "unresolvable") from None
    return str(addresses[0])


#: What a command's answer may hold beyond its literal (the FETCH line, untagged lines), in bytes.
ANSWER_ALLOWANCE = 64 * 1024
#: UIDs per ``UID SEARCH`` window (:meth:`Mailbox.uids_after`).
SEARCH_WINDOW = 10_000
#: ``UID SEARCH`` commands per :meth:`Mailbox.uids_after` call at most.
MAX_SEARCHES = 64
#: UIDs, ``UIDNEXT`` and ``UIDVALIDITY`` are 32-bit numbers (RFC 3501, 9051).
UID_MAX = 2**32 - 1
#: imaplib's own cap on one line.
_MAXLINE: int = getattr(imaplib, "_MAXLINE", 1_000_000)


class _Bounded:
    """Connects to a fixed address (the host name stays for TLS) and bounds what each command may cost.

    Per command (and for the greeting): at most :func:`literal_limit` plus
    :data:`ANSWER_ALLOWANCE` bytes read, across every literal and line, and a
    wall-clock deadline; every single read also waits at most the socket
    timeout. Past either, the connection is ended (it cannot be resynchronised)
    and :attr:`refusal` says why, since ``imaplib`` wraps the error it raised.
    """

    _address: str
    _max_literal: int
    _io_timeout: float
    _command_seconds: float
    _readbuf: list[bytes]
    host: str
    port: int
    sock: socket.socket
    #: ``literal`` or ``deadline`` once the connection was ended for it.
    refusal: str | None = None

    def _setup(self, address: str, max_literal: int, io_timeout: float, command_seconds: float) -> None:
        self._address, self._max_literal = address, max_literal
        self._io_timeout, self._command_seconds = io_timeout, command_seconds
        self._start_budget()

    def _start_budget(self) -> None:
        self._deadline = time.monotonic() + self._command_seconds
        self._spent = 0

    def _command(self, name: str, *args: object) -> object:
        self._start_budget()
        return super()._command(name, *args)  # type: ignore[misc]

    def _connect_socket(self, timeout: float | None) -> socket.socket:
        return socket.create_connection((self._address, self.port), timeout)

    def _refuse(self, refusal: str, message: str) -> NoReturn:
        self.refusal = refusal
        if refusal == "literal":
            raise LiteralTooLargeError(message)
        raise CommandDeadlineError(message)

    def _spend(self, count: int) -> None:
        self._spent += count
        if self._spent > self._max_literal + ANSWER_ALLOWANCE:
            self._refuse("literal", f"the server sent more than {self._max_literal + ANSWER_ALLOWANCE} bytes")

    def _recv(self) -> bytes:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self._refuse("deadline", f"the server took more than {self._command_seconds:.0f}s to answer")
        self.sock.settimeout(min(self._io_timeout, remaining))
        try:
            return self.sock.recv(DEFAULT_BUFFER_SIZE)
        except TimeoutError:
            if time.monotonic() >= self._deadline:
                self._refuse("deadline", f"the server took more than {self._command_seconds:.0f}s to answer")
            raise

    def _next_chunk(self, used: int) -> bytes | None:
        if used < len(self._readbuf):
            return self._readbuf[used]
        try:
            chunk = self._recv()
        except ConnectionError:
            return None
        if not chunk:
            return None
        self._readbuf.append(chunk)
        return chunk

    def read(self, size: int) -> bytes:
        """Read a literal of *size* bytes (``imaplib``'s own loop, with the bounds)."""
        if size > self._max_literal:
            self._refuse("literal", f"the server announced a literal of {size} bytes, more than {self._max_literal}")
        parts: list[bytes] = []
        wanted = size
        while wanted > 0:
            chunk = self._next_chunk(len(parts))
            if chunk is None:
                break
            if len(chunk) >= wanted:
                parts.append(chunk[:wanted])
                self._readbuf = [chunk[wanted:], *self._readbuf[len(parts) :]]
                break
            parts.append(chunk)
            wanted -= len(chunk)
        data = b"".join(parts)
        self._spend(len(data))
        return data

    def readline(self) -> bytes:
        """Read one line (``imaplib``'s own loop, with the bounds)."""
        parts: list[bytes] = []
        length = 0
        while length < _MAXLINE:
            chunk = self._next_chunk(len(parts))
            if chunk is None:
                break
            end = chunk.find(b"\n")
            if end != -1:
                parts.append(chunk[: end + 1])
                self._readbuf = [chunk[end + 1 :], *self._readbuf[len(parts) :]]
                break
            parts.append(chunk)
            length += len(chunk)
        line = b"".join(parts)
        self._spend(len(line))
        if len(line) > _MAXLINE:
            raise imaplib.IMAP4.error(f"got more than {_MAXLINE} bytes")
        return line


class _PlainConnection(_Bounded, imaplib.IMAP4):
    _tls_established: bool

    def __init__(
        self, host: str, port: int, *, address: str, max_literal: int, timeout: float, command_seconds: float
    ) -> None:
        self._setup(address, max_literal, timeout, command_seconds)
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        return self._connect_socket(timeout)

    def starttls(self, ssl_context: ssl.SSLContext | None = None) -> tuple[Literal["OK"], list[None]]:
        """Upgrade to TLS; nothing read in plain text outlives the upgrade.

        Bytes the server sent after its ``OK`` (still in the read buffer) would
        be read as if they came over TLS, so they end the connection. What was
        learnt before TLS (untagged answers, capabilities) is dropped, and the
        capabilities are asked for again over TLS.
        """
        if self._tls_established:
            raise self.abort("TLS session already established")
        if "STARTTLS" not in self.capabilities:
            raise self.abort("TLS not supported by server")
        context = ssl_context or ssl.create_default_context()
        typ, data = self._simple_command("STARTTLS")
        if typ != "OK":
            raise self.error("Couldn't establish TLS session")
        if any(self._readbuf):
            raise ImapError("The server sent more in plain text after accepting STARTTLS", "tls")
        self._readbuf = []
        self.untagged_responses = {}
        self.capabilities = ()
        self.sock = context.wrap_socket(self.sock, server_hostname=self.host)
        self._file = self.sock.makefile("rb")
        self._tls_established = True
        typ, data = self._simple_command("CAPABILITY")
        _typ, answer = self._untagged_response(typ, data, "CAPABILITY")
        if typ != "OK" or not answer or answer[-1] is None:
            raise self.error("no CAPABILITY response from server")
        self.capabilities = tuple(str(answer[-1], "ascii", "replace").upper().split())
        return "OK", [None]


class _TlsConnection(_Bounded, imaplib.IMAP4_SSL):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        address: str,
        max_literal: int,
        ssl_context: ssl.SSLContext,
        timeout: float,
        command_seconds: float,
    ) -> None:
        self._setup(address, max_literal, timeout, command_seconds)
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        # The certificate is checked against the configured host name, not the address.
        context: ssl.SSLContext = self.ssl_context
        return context.wrap_socket(self._connect_socket(timeout), server_hostname=self.host)


def open_connection(
    config: ImapConfig, timeout: float, address: str, *, command_seconds: float | None = None
) -> ImapConnection:
    """Connect to *address* for *config*'s host with TLS as it says; *timeout* bounds every network step.

    A server whose greeting is not an IMAP greeting raises :class:`ImapError`
    (``not_imap``), without the text it sent.
    """
    context = ssl.create_default_context()
    host, port = config.host, config.effective_port
    bounds = {
        "address": address,
        "max_literal": literal_limit(),
        "timeout": timeout,
        "command_seconds": command_seconds or get_settings().mail_in_imap_command_seconds,
    }
    try:
        if config.tls == "tls":
            return _TlsConnection(host, port, ssl_context=context, **bounds)  # type: ignore[arg-type]
        connection = _PlainConnection(host, port, **bounds)  # type: ignore[arg-type]
    except LiteralTooLargeError, CommandDeadlineError:
        raise ImapError(f"{host}:{port} did not answer as an IMAP server", "not_imap") from None
    except imaplib.IMAP4.error:
        raise ImapError(f"{host}:{port} did not answer as an IMAP server", "not_imap") from None
    if config.tls == "starttls":
        try:
            connection.starttls(ssl_context=context)
        except BaseException:
            _close_quietly(connection)
            raise
    return connection


def _close_quietly(connection: object) -> None:
    for name in ("logout", "shutdown"):
        try:
            getattr(connection, name)()
            return
        except Exception:  # noqa: BLE001, S112 - closing a broken connection; nothing to report
            continue


def _ok(result: tuple[str, Any], what: str, reason: str = "imap_error") -> list[Any]:
    typ, data = result
    if typ != "OK":
        raise ImapError(f"{what} failed: {_server_text(data)}", reason)
    return list(data or [])


def _server_text(data: object) -> str:
    if isinstance(data, list | tuple):
        data = b" ".join(d for d in data if isinstance(d, bytes))
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    return str(data or "no answer")


def _uid_value(values: list[Any] | None) -> int | None:
    """The first of an untagged response's *values* as a UID number, or None when there is none.

    Raises :class:`ImapError` for a number past 32 bits: no real server sends
    one, and it would make the UID ranges searched unbounded.
    """
    first = values[0] if values else None
    if first is None or not bytes(first).isdigit():
        return None
    value = int(first)
    if value > UID_MAX:
        raise ImapError(f"The server sent a UID value past 32 bits ({str(value)[:20]})")
    return value


def _has(capabilities: Iterable[str], name: str) -> bool:
    return name.upper() in {c.upper() for c in capabilities}


#: A refused login, without what the server said (it may echo the credentials).
_LOGIN_REFUSED = "Login failed: the server refused the user name or password"


class Mailbox:
    """One logged-in IMAP connection (blocking). Open with :meth:`open`, end with :meth:`close`."""

    def __init__(self, connection: ImapConnection) -> None:
        self._connection = connection
        self._capabilities: tuple[str, ...] = tuple(connection.capabilities)
        #: The selected folder's ``UIDNEXT``, when the server said it.
        self.uidnext: int | None = None
        #: Why the last :meth:`uids_after` stopped before ``UIDNEXT``: ``time`` or ``searches``.
        self.search_stopped: str | None = None
        #: When the last :meth:`uids_after` found nothing: every UID up to this one was searched.
        self.empty_through: int | None = None

    @classmethod
    def open(
        cls,
        config: ImapConfig,
        password: str,
        *,
        timeout: float,
        address: str,
        connect: Connector = open_connection,
        command_seconds: float | None = None,
    ) -> Self:
        """Connect to *address* (from :func:`resolve_address`) and log in.

        *command_seconds* bounds each command (default ``MAIL_IN_IMAP_COMMAND_SECONDS``).
        Raises :class:`ImapError`, ``OSError`` or ``ssl.SSLError``.
        """
        connection = connect(config, timeout, address, command_seconds=command_seconds)
        mailbox = cls(connection)
        try:
            mailbox._login(config.username, password)
        except BaseException:
            _close_quietly(connection)
            raise
        return mailbox

    def _login(self, username: str, password: str) -> None:
        if _CONTROL.search(password):
            raise ImapError("The password contains control characters, which IMAP cannot send", "config")
        try:
            if _has(self._capabilities, "AUTH=PLAIN"):
                # SASL PLAIN carries UTF-8; the LOGIN command only ASCII.
                credentials = f"\0{username}\0{password}".encode()
                result = self._connection.authenticate("PLAIN", lambda _challenge: credentials)
            elif _has(self._capabilities, "LOGINDISABLED"):
                raise ImapError("The server refuses to log in over this connection (LOGINDISABLED)", "login_failed")
            else:
                result = self._connection.login(_quote(username), password)
        except UnicodeEncodeError:
            raise ImapError(
                "The user name or password is not ASCII, and the server offers no AUTH=PLAIN to send it", "config"
            ) from None
        except imaplib.IMAP4.error:
            self._refusal()
            raise ImapError(_LOGIN_REFUSED, "login_failed") from None
        if result[0] != "OK":
            raise ImapError(_LOGIN_REFUSED, "login_failed")
        # The capabilities can change once logged in (MOVE, UIDPLUS).
        try:
            data = _ok(self._connection.capability(), "CAPABILITY")
            self._capabilities = tuple(_server_text(data).upper().split())
        except ImapError, imaplib.IMAP4.error:
            pass

    def select(self, folder: str) -> tuple[int, int]:
        """Select *folder* (read-write); returns its ``UIDVALIDITY`` and how many messages it holds."""
        try:
            data = _ok(self._connection.select(encode_folder(folder)), f"Opening the folder {folder!r}")
        except imaplib.IMAP4.error as exc:
            self._refusal()
            raise ImapError(f"Opening the folder {folder!r} failed: {exc}") from None
        _code, values = self._connection.response("UIDVALIDITY")
        uidvalidity = _uid_value(values)
        if uidvalidity is None:
            raise ImapError(f"The server gave no usable UIDVALIDITY for the folder {folder!r}")
        _code, following = self._connection.response("UIDNEXT")
        self.uidnext = _uid_value(following)
        count = int(data[0]) if data and data[0] and bytes(data[0]).isdigit() else 0
        return uidvalidity, count

    def _refusal(self) -> None:
        """Raise what ended the connection, when the bounds did: ``imaplib`` wraps it in a generic error."""
        refusal = getattr(self._connection, "refusal", None)
        if refusal == "literal":
            raise LiteralTooLargeError("the server sent more than a command may get")
        if refusal == "deadline":
            raise CommandDeadlineError("the server took too long to answer")

    def _uid(self, command: str, *args: str) -> list:
        try:
            return _ok(self._connection.uid(command, *args), f"UID {command}")
        except imaplib.IMAP4.error as exc:
            self._refusal()
            raise ImapError(f"UID {command} failed: {exc}") from None

    def _search(self, criteria: str, above: int) -> list[int]:
        data = self._uid("SEARCH", criteria)
        found = {int(n) for part in data if part for n in bytes(part).split() if n.isdigit()}
        # "n:*" also matches the highest UID when it is below n.
        return sorted(uid for uid in found if uid > above)

    def uids_after(self, last_uid: int, limit: int, *, seconds: float | None = None) -> list[int]:
        """Up to *limit* UIDs above *last_uid* not flagged ``\\Deleted``, ascending.

        Searched in windows of UIDs up to the folder's ``UIDNEXT``, so one
        answer never holds every UID of a large mailbox; an empty window
        doubles the next one, so a sparse UID range takes few searches. Only
        UIDs inside the window asked for count. At most :data:`MAX_SEARCHES`
        searches, and none once *seconds* have passed: :attr:`search_stopped`
        says which ended it, and :attr:`empty_through` how far an empty range
        was searched. Without ``UIDNEXT``, one search up to ``*``.
        """
        self.search_stopped, self.empty_through = None, None
        if self.uidnext is None:
            return self._search(f"UID {last_uid + 1}:* UNDELETED", last_uid)[:limit]
        deadline = None if seconds is None else time.monotonic() + seconds
        found: list[int] = []
        low, window, searches = last_uid + 1, SEARCH_WINDOW, 0
        while low < self.uidnext and len(found) < limit:
            if searches >= MAX_SEARCHES or (deadline is not None and time.monotonic() >= deadline):
                self.search_stopped = "searches" if searches >= MAX_SEARCHES else "time"
                break
            high = min(low + window - 1, self.uidnext - 1)
            batch = [uid for uid in self._search(f"UID {low}:{high} UNDELETED", low - 1) if uid <= high]
            searches += 1
            found.extend(batch)
            window = window if batch else window * 2
            low = high + 1
        if not found and low > last_uid + 1:
            self.empty_through = low - 1
        return found[:limit]

    def sizes(self, uids: list[int]) -> dict[int, int]:
        """``RFC822.SIZE`` of each of *uids* still there."""
        if not uids:
            return {}
        sizes: dict[int, int] = {}
        for part in self._uid("FETCH", ",".join(map(str, uids)), "(RFC822.SIZE)"):
            line = part[0] if isinstance(part, tuple) else part
            if not isinstance(line, bytes):
                continue
            uid, size = _UID.search(line), _SIZE.search(line)
            if uid and size:
                sizes[int(uid.group(1))] = int(size.group(1))
        return sizes

    def _fetch(self, uid: int, item: str, limit: int) -> bytes | None:
        for part in self._uid("FETCH", str(uid), f"(BODY.PEEK[{item}]<0.{limit}>)"):
            if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
                uid_match = _UID.search(part[0])
                if uid_match is None or int(uid_match.group(1)) == uid:
                    if len(part[1]) > limit:  # the server ignored the range
                        raise LiteralTooLargeError(f"the server sent {len(part[1])} bytes, more than {limit}")
                    return part[1]
        return None  # expunged meanwhile

    def fetch(self, uid: int) -> bytes | None:
        """Message *uid*, at most :func:`literal_limit` bytes (more means too large), without setting ``\\Seen``.

        None when it is gone.
        """
        return self._fetch(uid, "", literal_limit())

    def fetch_header(self, uid: int) -> bytes | None:
        """The header block of message *uid* (at most :data:`HEADER_FETCH_MAX`), without setting ``\\Seen``."""
        return self._fetch(uid, "HEADER", HEADER_FETCH_MAX)

    def exists(self, uid: int) -> bool:
        """Whether message *uid* is still in the folder."""
        for part in self._uid("FETCH", str(uid), "(UID)"):
            line = part[0] if isinstance(part, tuple) else part
            match = _UID.search(line) if isinstance(line, bytes) else None
            if match and int(match.group(1)) == uid:
                return True
        return False

    def mark_seen(self, uid: int) -> None:
        self._uid("STORE", str(uid), "+FLAGS.SILENT", "(\\Seen)")

    def _remove(self, uid: int) -> None:
        self._uid("STORE", str(uid), "+FLAGS.SILENT", "(\\Deleted \\Seen)")
        if _has(self._capabilities, "UIDPLUS"):
            # Only this message: a plain EXPUNGE would also remove what others marked deleted.
            self._uid("EXPUNGE", str(uid))

    def move(self, uid: int, folder: str) -> None:
        """Move message *uid* to *folder* (``MOVE``, else ``COPY`` and delete)."""
        target = encode_folder(folder)
        if _has(self._capabilities, "MOVE"):
            self._uid("MOVE", str(uid), target)
            return
        self._uid("COPY", str(uid), target)
        self._remove(uid)

    def delete(self, uid: int) -> None:
        """Delete message *uid* (without ``UIDPLUS`` it stays flagged ``\\Deleted`` until the folder is expunged)."""
        self._remove(uid)

    def after_fetch(self, config: ImapConfig, uid: int) -> None:
        """Apply *config*'s after-fetch action to message *uid*."""
        if config.after_fetch == "move" and config.move_to is not None:
            self.move(uid, config.move_to)
        elif config.after_fetch == "delete":
            self.delete(uid)
        else:
            self.mark_seen(uid)

    def close(self) -> None:
        """Log out; a connection already broken is just dropped."""
        _close_quietly(self._connection)


def _tls_reason(exc: ssl.SSLError) -> str:
    for name in ("verify_message", "reason"):
        value = getattr(exc, name, None)
        if value:
            return str(value)
    return exc.strerror or type(exc).__name__


def _network_failure(exc: OSError, where: str) -> tuple[str, str]:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "tls", f"TLS certificate of {where} not accepted: {_tls_reason(exc)}"
    if isinstance(exc, ssl.SSLError):
        return "tls", f"TLS with {where} failed: {_tls_reason(exc)}"
    if isinstance(exc, socket.gaierror):
        return "unresolvable", f"Host not found: {where}"
    if isinstance(exc, TimeoutError):
        return "timeout", f"Timed out talking to {where}"
    if isinstance(exc, ConnectionRefusedError):
        return "refused", f"Connection refused by {where}"
    if isinstance(exc, ConnectionError):
        return "network", f"Connection to {where} lost"
    return "network", f"Network error with {where}: {exc.strerror or type(exc).__name__}"


def _classify(exc: BaseException, where: str) -> tuple[str, str]:
    if isinstance(exc, ImapError):
        return exc.reason, str(exc)
    if isinstance(exc, OSError):
        return _network_failure(exc, where)
    if isinstance(exc, LiteralTooLargeError):
        return "too_large_literal", f"The server at {where} sent more than the size cap allows"
    if isinstance(exc, CommandDeadlineError):
        return "timeout", f"The server at {where} took too long to answer"
    if isinstance(exc, imaplib.IMAP4.abort):
        return "network", f"The server at {where} ended the connection: {exc}"
    if isinstance(exc, imaplib.IMAP4.error):
        return "imap_error", f"IMAP error from {where}: {exc}"
    return "internal", f"Polling {where} failed: {type(exc).__name__}"


def failure_reason(exc: BaseException) -> str:
    """The machine code of *exc*: ``not_imap``, ``blocked_address``, ``login_failed``, ``tls``, ``timeout``, ..."""
    return _classify(exc, "")[0]


def describe_failure(exc: BaseException, config: ImapConfig, password: str | None) -> str:
    """*exc* as one readable line (at most :data:`ERROR_MAX` characters), the password cut out.

    The exception keeps the server's whole text: the password is cut out of
    all of it first, and only then is the line shortened, so no part of a
    password survives at the cut.
    """
    _reason, text = _classify(exc, f"{config.host}:{config.effective_port}")
    if password:
        text = text.replace(password, "***")
    text = _CONTROL.sub(" ", text).strip()
    return text[:ERROR_MAX]
