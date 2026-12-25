"""The bounded IMAP connection under :mod:`.imap_client`: ``imaplib`` with a cap on what each command costs.

It connects to an address checked beforehand (the host name stays for SNI
and the certificate), refuses literals past the message cap, bounds the
bytes and the time of every command, keeps untagged answers for one command
only, ends the whole connection at its lifetime, and upgrades STARTTLS
without keeping anything read in plain text.
"""

from __future__ import annotations

import contextlib
import imaplib
import socket
import ssl
import threading
import time
from collections.abc import Buffer
from io import DEFAULT_BUFFER_SIZE
from typing import Any, Literal, NoReturn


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


class AnswerFloodError(imaplib.IMAP4.abort):
    """An answer past the command's byte or entry budget in lines (not one literal): noise, not the message."""


class LifetimeOverError(CommandDeadlineError):
    """The connection's lifetime (the run's time) ran out, whatever was running then."""


#: What a command's answer may hold beyond its literal (the FETCH line, untagged lines), in bytes.
ANSWER_ALLOWANCE = 64 * 1024
#: imaplib's own cap on one line.
_MAXLINE: int = getattr(imaplib, "_MAXLINE", 1_000_000)
#: Seconds a ``LOGOUT`` may take: the run is over, nothing is waited for.
LOGOUT_SECONDS = 5.0
#: Untagged answers one command may get (a sizes batch has one per message).
MAX_UNTAGGED = 5000


class _Bounded:
    """Connects to a fixed address (the host name stays for TLS) and bounds what each command may cost.

    Per command (and for the greeting): at most what the command was allowed
    (:meth:`allow`, else :data:`ANSWER_ALLOWANCE`; only a body fetch gets the
    message cap) plus :data:`ANSWER_ALLOWANCE` bytes read, across every
    literal and line, at most :data:`MAX_UNTAGGED` untagged answers, and a
    wall-clock deadline; every single read also waits at most the socket
    timeout. Past either, the connection is ended (it cannot be resynchronised)
    and :attr:`refusal` says why, since ``imaplib`` wraps the error it raised.
    Untagged answers are kept for one command only, so what the connection
    holds stays within one command's budget. With a *lifetime*, a watchdog
    shuts the live socket (the TLS one once wrapped) down when it is over,
    whatever is running then (the TLS handshake, a send), no command's
    deadline goes past it, and no single wait (connect, handshake, send,
    read) is longer than what is left of it.
    """

    _address: str
    _max_literal: int
    _io_timeout: float
    _command_seconds: float
    _readbuf: list[bytes]
    host: str
    port: int
    sock: socket.socket
    #: ``literal``, ``flood``, ``deadline`` or ``lifetime`` once the connection was ended for it.
    refusal: str | None = None
    _end: float | None = None
    _watchdog: threading.Timer | None = None
    #: The socket the watchdog shuts down: the plain one, then the TLS one wrapping it.
    _live: socket.socket | None = None
    is_readonly: bool
    #: What the running command may read beyond :data:`ANSWER_ALLOWANCE`, and its largest literal.
    _limit: int = 0
    _next_limit: int | None = None
    _entries: int = 0

    untagged_responses: dict[str, list[Any]]

    def _setup(
        self,
        address: str,
        max_literal: int,
        io_timeout: float,
        command_seconds: float,
        lifetime: float | None = None,
    ) -> None:
        self._address, self._max_literal = address, max_literal
        self._io_timeout, self._command_seconds = io_timeout, command_seconds
        self._end = None if lifetime is None else time.monotonic() + lifetime
        self._watchdog = None
        self._live = None
        self._live_lock = threading.Lock()
        self._start_budget()

    def _io_bound(self) -> float:
        """The longest one wait may take: the socket timeout, or less when the lifetime is nearly over."""
        if self._end is None:
            return self._io_timeout
        return min(self._io_timeout, max(self._end - time.monotonic(), 0.01))

    def allow(self, size: int | None) -> None:
        """Let the next command read up to *size* bytes more (a literal that large), at most the message cap.

        None takes back an allowance no command used.
        """
        self._next_limit = None if size is None else min(size, self._max_literal)

    def _start_budget(self) -> None:
        deadline = time.monotonic() + self._command_seconds
        self._deadline = deadline if self._end is None else min(deadline, self._end)
        self._spent = 0
        self._entries = 0
        self._limit = ANSWER_ALLOWANCE if self._next_limit is None else self._next_limit
        self._next_limit = None
        sock = getattr(self, "sock", None)
        if sock is not None:  # the last read of the previous command may have shortened it
            sock.settimeout(self._io_bound())

    def _command(self, name: str, *args: object) -> object:
        self._start_budget()
        # What earlier commands left unclaimed (unsolicited answers) is not kept: the next one starts
        # empty. Only imaplib's own check that the folder turned read-only meanwhile is kept.
        turned_readonly = "READ-ONLY" in self.untagged_responses and not self.is_readonly
        self.untagged_responses.clear()
        if turned_readonly:
            raise imaplib.IMAP4.readonly(f"{self.host}: mailbox status changed to READ-ONLY")
        return super()._command(name, *args)  # type: ignore[misc]

    def send(self, data: Buffer) -> None:
        self.sock.settimeout(self._io_bound())
        super().send(data)  # type: ignore[misc]

    def _connect_socket(self, timeout: float | None) -> socket.socket:
        wait = self._io_bound() if timeout is None else min(timeout, self._io_bound())
        sock = socket.create_connection((self._address, self.port), wait)
        self._track(sock)
        if self._end is not None:
            self._watchdog = threading.Timer(max(self._end - time.monotonic(), 0.0), self._expire)
            self._watchdog.daemon = True
            self._watchdog.start()
        return sock

    def _track(self, sock: socket.socket) -> None:
        """Make *sock* the one the watchdog shuts down (at once, when the lifetime is already over)."""
        with self._live_lock:
            self._live = sock
            if self.refusal == "lifetime":
                _cut(sock)

    def _wrap_tls(self, raw: socket.socket, context: ssl.SSLContext) -> ssl.SSLSocket:
        """TLS on *raw*, the certificate checked against the host name; the handshake within the lifetime."""
        tls = context.wrap_socket(raw, server_hostname=self.host, do_handshake_on_connect=False)
        self._track(tls)
        try:
            tls.settimeout(self._io_bound())
            tls.do_handshake()
        except OSError:
            with contextlib.suppress(OSError):
                tls.close()
            if self.refusal == "lifetime":
                raise LifetimeOverError("the TLS handshake took longer than the connection may live") from None
            raise
        return tls

    def _expire(self) -> None:
        """The lifetime is over: end the connection wherever it is (a blocked read, send or handshake fails)."""
        with self._live_lock:
            self.refusal = self.refusal or "lifetime"
            if self._live is not None:
                _cut(self._live)

    def _stop_watchdog(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()

    def shutdown(self) -> None:
        self._stop_watchdog()
        super().shutdown()  # type: ignore[misc]

    def logout(self) -> tuple[str, Any]:
        """End the session; after a refusal (the stream is out of step) only drop the connection."""
        if self.refusal is not None:
            self.shutdown()
            return "BYE", [None]
        self._command_seconds = min(self._command_seconds, LOGOUT_SECONDS)
        return super().logout()  # type: ignore[misc,no-any-return]

    def _refuse(self, refusal: str, message: str) -> NoReturn:
        self.refusal = refusal
        if refusal == "literal":
            raise LiteralTooLargeError(message)
        if refusal == "flood":
            raise AnswerFloodError(message)
        if refusal == "lifetime":
            raise LifetimeOverError(message)
        raise CommandDeadlineError(message)

    def _check_time(self) -> float:
        """Refuse once the lifetime or the command's deadline is over; otherwise what is left of the deadline."""
        now = time.monotonic()
        if self._end is not None and now >= self._end:
            self._refuse("lifetime", "the connection lived as long as the run allows")
        remaining = self._deadline - now
        if remaining <= 0:
            self._refuse("deadline", f"the server took more than {self._command_seconds:.0f}s to answer")
        return remaining

    def _spend(self, count: int) -> None:
        self._spent += count
        if self._spent > self._limit + ANSWER_ALLOWANCE:
            self._refuse("flood", f"the server sent more than {self._limit + ANSWER_ALLOWANCE} bytes")

    def _append_untagged(self, typ: str, dat: bytes) -> None:
        self._entries += 1
        if self._entries > MAX_UNTAGGED:
            self._refuse("flood", f"the server sent more than {MAX_UNTAGGED} untagged answers")
        super()._append_untagged(typ, dat)  # type: ignore[misc]

    def _recv(self) -> bytes:
        remaining = self._check_time()
        self.sock.settimeout(min(self._io_timeout, remaining))
        try:
            return self.sock.recv(DEFAULT_BUFFER_SIZE)
        except TimeoutError:
            self._check_time()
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
        if size > self._limit:
            self._refuse("literal", f"the server announced a literal of {size} bytes, more than {self._limit}")
        if self._spent + size > self._limit + ANSWER_ALLOWANCE:
            self._refuse("flood", f"the server sent more than {self._limit + ANSWER_ALLOWANCE} bytes")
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
        if len(line) > _MAXLINE:  # the stream is out of step after it: the connection ends
            self._refuse("flood", f"the server sent a line of more than {_MAXLINE} bytes")
        return line


class _PlainConnection(_Bounded, imaplib.IMAP4):
    _tls_established: bool

    def __init__(
        self,
        host: str,
        port: int,
        *,
        address: str,
        max_literal: int,
        timeout: float,
        command_seconds: float,
        lifetime: float | None = None,
    ) -> None:
        self._setup(address, max_literal, timeout, command_seconds, lifetime)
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
        try:
            typ, data = self._simple_command("STARTTLS")
        except imaplib.IMAP4.abort:
            raise  # the link or a bound, not a refusal
        except imaplib.IMAP4.error:
            typ = "NO"
        if typ != "OK":  # whatever the server said in plain text, unchecked, is not repeated
            raise ImapError("The server refused STARTTLS", "tls")
        if any(self._readbuf):
            raise ImapError("The server sent more in plain text after accepting STARTTLS", "tls")
        self._readbuf = []
        self.untagged_responses = {}
        self.capabilities = ()
        self.sock = self._wrap_tls(self.sock, context)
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
        lifetime: float | None = None,
    ) -> None:
        self._setup(address, max_literal, timeout, command_seconds, lifetime)
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        # The certificate is checked against the configured host name, not the address.
        context: ssl.SSLContext = self.ssl_context
        raw = self._connect_socket(timeout)
        try:
            return self._wrap_tls(raw, context)
        except BaseException:
            # imaplib does not shut a connection down whose open() failed: stop the watchdog here.
            self._stop_watchdog()
            raw.close()
            raise


def _cut(sock: socket.socket) -> None:
    """Shut *sock* down for both ways, from another thread; a TLS socket at its plain socket level.

    ``SSLSocket.shutdown`` would drop its TLS state under a read running
    meanwhile; the plain ``socket.shutdown`` only makes that read fail.
    """
    with contextlib.suppress(OSError):
        if isinstance(sock, socket.socket):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        else:  # a stand-in in a test
            sock.shutdown(socket.SHUT_RDWR)
