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
from collections.abc import Callable, Iterable
from typing import Any, Literal, Protocol, Self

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
#: The most server text kept in an error.
_SERVER_TEXT_MAX = 200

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
    """The server sent (or announced) a literal larger than asked for; the connection cannot go on."""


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


#: Opens a connection to the checked address, TLS included (``tls`` or ``starttls``), not logged in yet.
Connector = Callable[[ImapConfig, float, str], ImapConnection]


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


class _Bounded:
    """Connects to a fixed address (the host name stays for TLS) and bounds every literal read."""

    _address: str
    _max_literal: int
    host: str
    port: int

    def _connect_socket(self, timeout: float | None) -> socket.socket:
        return socket.create_connection((self._address, self.port), timeout)

    def read(self, size: int) -> bytes:
        if size > self._max_literal:
            raise LiteralTooLargeError(f"the server sent a literal of {size} bytes, more than {self._max_literal}")
        data: bytes = super().read(size)  # type: ignore[misc]
        return data


class _PlainConnection(_Bounded, imaplib.IMAP4):
    def __init__(self, host: str, port: int, *, address: str, max_literal: int, timeout: float) -> None:
        self._address, self._max_literal = address, max_literal
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        return self._connect_socket(timeout)


class _TlsConnection(_Bounded, imaplib.IMAP4_SSL):
    def __init__(
        self, host: str, port: int, *, address: str, max_literal: int, ssl_context: ssl.SSLContext, timeout: float
    ) -> None:
        self._address, self._max_literal = address, max_literal
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        # The certificate is checked against the configured host name, not the address.
        context: ssl.SSLContext = self.ssl_context
        return context.wrap_socket(self._connect_socket(timeout), server_hostname=self.host)


def open_connection(config: ImapConfig, timeout: float, address: str) -> ImapConnection:
    """Connect to *address* for *config*'s host with TLS as it says; *timeout* bounds every network step.

    A server whose greeting is not an IMAP greeting raises :class:`ImapError`
    (``not_imap``), without the text it sent.
    """
    context = ssl.create_default_context()
    host, port, limit = config.host, config.effective_port, literal_limit()
    try:
        if config.tls == "tls":
            return _TlsConnection(host, port, address=address, max_literal=limit, ssl_context=context, timeout=timeout)
        connection = _PlainConnection(host, port, address=address, max_literal=limit, timeout=timeout)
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
        raise ImapError(f"{what} failed: {_clip(_server_text(data))}", reason)
    return list(data or [])


def _server_text(data: object) -> str:
    if isinstance(data, list | tuple):
        data = b" ".join(d for d in data if isinstance(d, bytes))
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    return str(data or "no answer")


def _has(capabilities: Iterable[str], name: str) -> bool:
    return name.upper() in {c.upper() for c in capabilities}


class Mailbox:
    """One logged-in IMAP connection (blocking). Open with :meth:`open`, end with :meth:`close`."""

    def __init__(self, connection: ImapConnection) -> None:
        self._connection = connection
        self._capabilities: tuple[str, ...] = tuple(connection.capabilities)

    @classmethod
    def open(
        cls, config: ImapConfig, password: str, *, timeout: float, address: str, connect: Connector = open_connection
    ) -> Self:
        """Connect to *address* (from :func:`resolve_address`) and log in.

        Raises :class:`ImapError`, ``OSError`` or ``ssl.SSLError``.
        """
        connection = connect(config, timeout, address)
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
        except imaplib.IMAP4.error as exc:
            raise ImapError(f"Login failed: {_clip(exc)}", "login_failed") from None
        _ok(result, "Login", "login_failed")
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
            raise ImapError(f"Opening the folder {folder!r} failed: {_clip(exc)}") from None
        _code, values = self._connection.response("UIDVALIDITY")
        if not values or values[0] is None:
            raise ImapError(f"The server gave no UIDVALIDITY for the folder {folder!r}")
        count = int(data[0]) if data and data[0] and bytes(data[0]).isdigit() else 0
        return int(values[0]), count

    def _uid(self, command: str, *args: str) -> list:
        try:
            return _ok(self._connection.uid(command, *args), f"UID {command}")
        except imaplib.IMAP4.error as exc:
            raise ImapError(f"UID {command} failed: {_clip(exc)}") from None

    def uids_after(self, last_uid: int) -> list[int]:
        """The UIDs above *last_uid*, ascending."""
        data = self._uid("SEARCH", f"UID {last_uid + 1}:*")
        found = {int(n) for part in data if part for n in bytes(part).split() if n.isdigit()}
        # "n:*" also matches the highest UID when it is below n.
        return sorted(uid for uid in found if uid > last_uid)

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


def _clip(value: object) -> str:
    """Server text for an error: one line, at most :data:`_SERVER_TEXT_MAX` characters."""
    return _CONTROL.sub(" ", str(value)).strip()[:_SERVER_TEXT_MAX]


def _classify(exc: BaseException, where: str) -> tuple[str, str]:
    if isinstance(exc, ImapError):
        return exc.reason, str(exc)
    if isinstance(exc, OSError):
        return _network_failure(exc, where)
    if isinstance(exc, LiteralTooLargeError):
        return "too_large_literal", f"The server at {where} sent more than the size cap allows"
    if isinstance(exc, imaplib.IMAP4.abort):
        return "network", f"The server at {where} ended the connection: {_clip(exc)}"
    if isinstance(exc, imaplib.IMAP4.error):
        return "imap_error", f"IMAP error from {where}: {_clip(exc)}"
    return "internal", f"Polling {where} failed: {type(exc).__name__}"


def failure_reason(exc: BaseException) -> str:
    """The machine code of *exc*: ``not_imap``, ``blocked_address``, ``login_failed``, ``tls``, ``timeout``, ..."""
    return _classify(exc, "")[0]


def describe_failure(exc: BaseException, config: ImapConfig, password: str | None) -> str:
    """*exc* as one readable line (at most :data:`ERROR_MAX` characters), the password cut out."""
    _reason, text = _classify(exc, f"{config.host}:{config.effective_port}")
    if password:
        text = text.replace(password, "***")
    text = _CONTROL.sub(" ", text).strip()
    return text[:ERROR_MAX]
