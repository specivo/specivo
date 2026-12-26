"""A small IMAP server on a real socket, for the tests of what ``imaplib`` itself reads.

The stub in ``inbound_mail_imap.py`` answers above ``imaplib``; this one
speaks the wire protocol on ``127.0.0.1``, so the bounds of the connection
classes (literal size, bytes per command, deadline) run for real. It knows
just enough IMAP for the poller: CAPABILITY, AUTHENTICATE PLAIN, SELECT,
UID SEARCH, UID FETCH (sizes, bounded bodies and headers), UID STORE, LOGOUT.

Misbehaviour per message, set before the poll: :attr:`ScriptedImapServer.huge`
(the UIDs answered with a literal far over any cap, whatever range was asked),
:attr:`ScriptedImapServer.flood` (a FETCH answered first with many short
untagged lines) and :attr:`ScriptedImapServer.drip` (a FETCH answered one byte
at a time).
"""

from __future__ import annotations

import base64
import contextlib
import re
import socket
import threading
import time

USERNAME = "poller@example.com"
PASSWORD = "Tide-pool 42 mailbox"
UIDVALIDITY = 5

_FETCH = re.compile(rb"UID FETCH (\S+) \((.*)\)$", re.IGNORECASE)
_PARTIAL = re.compile(rb"BODY\.PEEK\[(HEADER)?\](?:<0\.(\d+)>)?")


class ScriptedImapServer:
    """Serves every connection on its own thread until :meth:`close`."""

    def __init__(self, messages: dict[int, bytes]) -> None:
        self.messages = dict(messages)
        self.huge: set[int] = set()
        self.flood: set[int] = set()
        self.drip: set[int] = set()
        self.drip_delay = 0.05
        #: Bytes of an unsolicited ``* XJUNK`` literal sent ahead of every answer.
        self.junk_size = 0
        #: The tagged answer to every ``UID FETCH`` instead of the data (``BAD ...``, ``NO ...``).
        self.fetch_refusal: bytes | None = None
        #: Bytes of untagged lines sent ahead of the SELECT answer.
        self.select_flood = 0
        #: Short untagged lines sent ahead of every body fetch answer.
        self.many_untagged = 0
        self.seen: set[int] = set()
        self.logins = 0
        self.commands: list[bytes] = []
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.port: int = self._listener.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self._listener.close()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with connection, contextlib.suppress(OSError):
            connection.settimeout(10)
            reader = connection.makefile("rb")
            connection.sendall(b"* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN UIDPLUS] ready\r\n")
            while not self._stop.is_set():
                line = reader.readline()
                if not line:
                    return
                tag, _, rest = line.rstrip(b"\r\n").partition(b" ")
                self.commands.append(rest)
                if self.junk_size:
                    connection.sendall(f"* XJUNK {{{self.junk_size}}}\r\n".encode() + b"j" * self.junk_size + b"\r\n")
                if not self._answer(connection, reader, tag, rest):
                    return

    def _answer(self, connection: socket.socket, reader, tag: bytes, rest: bytes) -> bool:
        upper = rest.upper()
        send = connection.sendall
        if upper.startswith(b"CAPABILITY"):
            send(b"* CAPABILITY IMAP4rev1 AUTH=PLAIN UIDPLUS\r\n" + tag + b" OK done\r\n")
        elif upper.startswith(b"AUTHENTICATE PLAIN"):
            send(b"+ \r\n")
            _authz, user, password = base64.b64decode(reader.readline().strip()).split(b"\0")
            if (user.decode(), password.decode()) == (USERNAME, PASSWORD):
                self.logins += 1
                send(tag + b" OK logged in\r\n")
            else:
                send(tag + b" NO [AUTHENTICATIONFAILED] " + password + b" is wrong\r\n")
        elif upper.startswith(b"SELECT"):
            next_uid = max(self.messages, default=0) + 1
            if self.select_flood:
                send(b"* OK " + b"s" * 1000 + b"\r\n" * 1)
                for _ in range(self.select_flood // 1000):
                    send(b"* OK " + b"s" * 1000 + b"\r\n")
            send(
                f"* {len(self.messages)} EXISTS\r\n* OK [UIDVALIDITY {UIDVALIDITY}] ok\r\n"
                f"* OK [UIDNEXT {next_uid}] ok\r\n".encode()
                + tag
                + b" OK [READ-WRITE] done\r\n"
            )
        elif upper.startswith(b"UID SEARCH"):
            send(b"* SEARCH " + " ".join(map(str, sorted(self.messages))).encode() + b"\r\n" + tag + b" OK done\r\n")
        elif upper.startswith(b"UID FETCH") and self.fetch_refusal is not None:
            send(tag + b" " + self.fetch_refusal + b"\r\n")
        elif upper.startswith(b"UID FETCH"):
            return self._fetch(connection, tag, rest)
        elif upper.startswith(b"UID STORE"):
            self.seen.add(int(rest.split()[2]))
            send(tag + b" OK done\r\n")
        elif upper.startswith(b"LOGOUT"):
            send(b"* BYE bye\r\n" + tag + b" OK done\r\n")
            return False
        else:
            send(tag + b" BAD unknown\r\n")
        return True

    def _fetch(self, connection: socket.socket, tag: bytes, rest: bytes) -> bool:
        match = _FETCH.match(rest)
        assert match, rest
        uids = [int(u) for u in match.group(1).split(b",")]
        items = match.group(2)
        for seq, uid in enumerate(uids, start=1):
            raw = self.messages.get(uid)
            if raw is None:
                continue
            if items.upper() == b"RFC822.SIZE":
                connection.sendall(f"* {seq} FETCH (UID {uid} RFC822.SIZE 900)\r\n".encode())
                continue
            if uid in self.huge:
                # Announce far more than any cap allows, then send nothing more: the client must refuse first.
                connection.sendall(f"* {seq} FETCH (UID {uid} BODY[] {{{200 * 1024 * 1024}}}\r\n".encode())
                return True
            if uid in self.flood:
                line = b"* OK " + b"f" * 1000 + b"\r\n"
                with contextlib.suppress(OSError):
                    for _ in range(3000):
                        connection.sendall(line)
                return True
            if uid in self.drip:
                with contextlib.suppress(OSError):
                    for byte in b"* 1 FETCH (UID 1 BODY[] {100}\r\n" + b"d" * 100:
                        connection.sendall(bytes([byte]))
                        time.sleep(self.drip_delay)
                return True
            if self.many_untagged and b"BODY.PEEK[]" in items.upper():
                connection.sendall(b"* A\r\n" * self.many_untagged)
            part = _PARTIAL.search(items)
            assert part, items
            data = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n" if part.group(1) else raw
            if part.group(2) is not None:
                data = data[: int(part.group(2))]
            name = b"BODY[HEADER]" if part.group(1) else b"BODY[]"
            if part.group(2) is not None:
                name += b"<0>"
            connection.sendall(f"* {seq} FETCH (UID {uid} ".encode() + name + f" {{{len(data)}}}\r\n".encode())
            connection.sendall(data + b")\r\n")
        connection.sendall(tag + b" OK done\r\n")
        return True
