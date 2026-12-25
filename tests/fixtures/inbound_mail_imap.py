"""A stub IMAP server for the IMAP mail source tests, and a helper to create a source.

:class:`FakeServer` keeps folders of messages with UIDs and flags across
connections (each poll opens a new one); :meth:`FakeServer.connector` is the
``connect`` the poller takes. Each connection answers the way ``imaplib``
does (``(typ, data)`` tuples, literals as ``(header, bytes)`` pairs) and
records every command in :attr:`FakeServer.commands`, so a test can say what
was fetched and what was not.
"""

from __future__ import annotations

import imaplib
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.inbound_mail import MailSource
from specivo.services.inbound_mail.sources.admin import MailSourceService
from specivo.services.inbound_mail.sources.imap_client import ImapConfig

USERNAME = "poller@example.com"
PASSWORD = "Tide-pool 42 mailbox"


@dataclass
class FakeMessage:
    uid: int
    raw: bytes
    flags: set[str] = field(default_factory=set)


@dataclass
class _Folder:
    uidvalidity: int
    next_uid: int = 1
    messages: list[FakeMessage] = field(default_factory=list)


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


def _uid_set(value: str) -> set[int]:
    return {int(n) for n in value.split(",") if n}


class FakeServer:
    """Folders, messages and the commands received, shared by every connection."""

    def __init__(
        self,
        *,
        capabilities: tuple[str, ...] = ("IMAP4REV1", "AUTH=PLAIN", "MOVE", "UIDPLUS"),
        uidvalidity: int = 7,
    ) -> None:
        self.capabilities = capabilities
        self.folders: dict[str, _Folder] = {"INBOX": _Folder(uidvalidity), "Archive": _Folder(1)}
        self.commands: list[str] = []
        self.logins = 0
        #: Raise this (once) when the command starting with the key is sent: ``{"STORE": IMAP4.abort("gone")}``.
        self.fail_once: dict[str, BaseException] = {}
        #: Raised by the connector instead of connecting.
        self.connect_error: BaseException | None = None
        #: The addresses connected to.
        self.connected_to: list[str] = []
        #: ``RFC822.SIZE`` answered instead of the real size, per UID.
        self.lie_about_size: dict[int, int] = {}
        #: Answer no ``RFC822.SIZE`` at all.
        self.no_sizes = False
        #: Send the whole message even when only a part was asked for.
        self.ignore_partial = False
        #: Answer no ``UIDNEXT`` on SELECT.
        self.no_uidnext = False
        #: How many ``UID SEARCH`` commands were sent.
        self.searches = 0
        #: UIDs whose body FETCH is answered without a literal (a form the poller cannot read).
        self.unreadable: set[int] = set()
        #: ``UIDNEXT`` answered instead of the folder's own.
        self.uidnext_answer: int | None = None
        #: UIDs added to every ``UID SEARCH`` answer, whatever range was asked for.
        self.stray_uids: list[int] = []
        #: Fail the test past this many ``UID SEARCH`` commands (a runaway search loop).
        self.search_limit: int | None = None
        #: Answer the ``RFC822.SIZE`` batch with NO.
        self.sizes_refused = False
        #: The ``lifetime`` each connection was opened with.
        self.lifetimes: list[float | None] = []

    def add(self, raw: bytes, folder: str = "INBOX") -> int:
        box = self.folders[folder]
        uid = box.next_uid
        box.next_uid += 1
        box.messages.append(FakeMessage(uid, raw))
        return uid

    def renumber(self, folder: str = "INBOX") -> None:
        """A new ``UIDVALIDITY`` and new UIDs for every message (a rebuilt mailbox)."""
        box = self.folders[folder]
        box.uidvalidity += 1
        box.next_uid = 1
        for message in box.messages:
            message.uid = box.next_uid
            box.next_uid += 1

    def message(self, uid: int, folder: str = "INBOX") -> FakeMessage | None:
        return next((m for m in self.folders[folder].messages if m.uid == uid), None)

    def connector(self) -> Callable[[ImapConfig, float], FakeConnection]:
        def connect(
            config: ImapConfig,
            timeout: float,
            address: str,
            *,
            command_seconds: float | None = None,
            lifetime: float | None = None,
        ) -> FakeConnection:
            assert timeout > 0
            self.lifetimes.append(lifetime)
            if self.connect_error is not None:
                raise self.connect_error
            self.connected_to.append(address)
            return FakeConnection(self)

        return connect

    def fetched_bodies(self) -> list[str]:
        """The FETCH commands that downloaded a message body (bounded or not)."""
        return [c for c in self.commands if c.startswith("UID FETCH") and "BODY.PEEK[]" in c]


class FakeConnection:
    """One connection, answering as ``imaplib.IMAP4`` does."""

    def __init__(self, server: FakeServer) -> None:
        self.server = server
        self.capabilities = server.capabilities
        self.selected: str | None = None
        self.logged_in = False

    def _log(self, command: str) -> None:
        self.server.commands.append(command)
        for prefix, error in list(self.server.fail_once.items()):
            if command.startswith(prefix):
                del self.server.fail_once[prefix]
                raise error

    def _check(self, username: str, password: str) -> tuple[str, list[bytes]]:
        if (username, password) != (USERNAME, PASSWORD):
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        self.logged_in = True
        self.server.logins += 1
        return "OK", [b"Logged in"]

    def authenticate(self, mechanism: str, authobject: Callable[[bytes], bytes | None]) -> tuple[str, list[bytes]]:
        self._log(f"AUTHENTICATE {mechanism}")
        data = authobject(b"") or b""
        _authz, username, password = data.split(b"\0")
        return self._check(username.decode(), password.decode())

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self._log("LOGIN")
        return self._check(_unquote(user), password)

    def capability(self) -> tuple[str, list[bytes]]:
        self._log("CAPABILITY")
        return "OK", [" ".join(self.capabilities).encode()]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        assert self.logged_in
        self._log(f"SELECT {mailbox}")
        name = _unquote(mailbox)
        if name not in self.server.folders:
            return "NO", [b"[NONEXISTENT] No such folder"]
        self.selected = name
        return "OK", [str(len(self.server.folders[name].messages)).encode()]

    def response(self, code: str) -> tuple[str, list[bytes | None]]:
        if self.selected is None:
            return code, [None]
        box = self.server.folders[self.selected]
        if code == "UIDVALIDITY":
            return code, [str(box.uidvalidity).encode()]
        assert code == "UIDNEXT", code
        if self.server.no_uidnext:
            return code, [None]
        uidnext = self.server.uidnext_answer if self.server.uidnext_answer is not None else box.next_uid
        return code, [str(uidnext).encode()]

    def _box(self) -> _Folder:
        assert self.selected is not None, "no folder selected"
        return self.server.folders[self.selected]

    def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
        self._log(" ".join(("UID", command, *args)))
        handler = getattr(self, f"_uid_{command.lower()}")
        result: tuple[str, list[object]] = handler(*args)
        return result

    def _uid_search(self, criteria: str) -> tuple[str, list[object]]:
        match = re.fullmatch(r"UID (\d+):(\d+|\*) UNDELETED", criteria)
        assert match, criteria
        self.server.searches += 1
        limit = self.server.search_limit
        assert limit is None or self.server.searches <= limit, f"more than {limit} searches"
        low = int(match.group(1))
        live = [m.uid for m in self._box().messages if "\\Deleted" not in m.flags]
        if match.group(2) == "*":
            found = [u for u in live if u >= low]
            if not found and live:
                found = [max(live)]  # "n:*" matches the highest UID even below n (RFC 3501)
        else:
            found = [u for u in live if low <= u <= int(match.group(2))]
        found += self.server.stray_uids
        return "OK", [" ".join(map(str, found)).encode()]

    def _literal(self, message: FakeMessage, items: str) -> tuple[str, bytes]:
        match = re.fullmatch(r"\(BODY\.PEEK\[(HEADER)?\](?:<0\.(\d+)>)?\)", items)
        assert match, items
        section = match.group(1) or ""
        data = message.raw
        if section:
            data = re.split(rb"\r?\n\r?\n", message.raw, maxsplit=1)[0] + b"\r\n\r\n"
        if match.group(2) is not None and not self.server.ignore_partial:
            data = data[: int(match.group(2))]
        return f"BODY[{section}]<0>" if match.group(2) is not None else f"BODY[{section}]", data

    def _uid_fetch(self, uids: str, items: str) -> tuple[str, list[object]]:
        wanted = _uid_set(uids)
        data: list[object] = []
        for seq, message in enumerate(self._box().messages, start=1):
            if message.uid not in wanted:
                continue
            if items == "(UID)":
                data.append(f"{seq} (UID {message.uid})".encode())
                continue
            if items == "(RFC822.SIZE)":
                if self.server.sizes_refused:
                    return "NO", [b"Some messages could not be FETCHed"]
                if self.server.no_sizes:
                    data.append(f"{seq} (UID {message.uid})".encode())
                    continue
                size = self.server.lie_about_size.get(message.uid, len(message.raw))
                data.append(f"{seq} (UID {message.uid} RFC822.SIZE {size})".encode())
                continue
            if message.uid in self.server.unreadable:
                data.append(f'{seq} (UID {message.uid} BODY[] "quoted")'.encode())
                continue
            name, literal = self._literal(message, items)
            data += [(f"{seq} (UID {message.uid} {name} {{{len(literal)}}}".encode(), literal), b")"]
        return "OK", data or [None]

    def _uid_store(self, uids: str, mode: str, flags: str) -> tuple[str, list[object]]:
        assert mode == "+FLAGS.SILENT"
        names = set(flags.strip("()").split())
        for message in self._box().messages:
            if message.uid in _uid_set(uids):
                message.flags |= names
        return "OK", [None]

    def _uid_copy(self, uids: str, folder: str) -> tuple[str, list[object]]:
        if _unquote(folder) not in self.server.folders:
            return "NO", [b"[TRYCREATE] No such folder"]
        target = self.server.folders[_unquote(folder)]
        for message in list(self._box().messages):
            if message.uid in _uid_set(uids):
                target.messages.append(FakeMessage(target.next_uid, message.raw))
                target.next_uid += 1
        return "OK", [None]

    def _uid_move(self, uids: str, folder: str) -> tuple[str, list[object]]:
        if _unquote(folder) not in self.server.folders:
            return "NO", [b"[TRYCREATE] No such folder"]
        self._uid_copy(uids, folder)
        box = self._box()
        box.messages = [m for m in box.messages if m.uid not in _uid_set(uids)]
        return "OK", [None]

    def _uid_expunge(self, uids: str) -> tuple[str, list[object]]:
        box = self._box()
        box.messages = [m for m in box.messages if not (m.uid in _uid_set(uids) and "\\Deleted" in m.flags)]
        return "OK", [None]

    def logout(self) -> tuple[str, list[bytes]]:
        self.server.commands.append("LOGOUT")
        return "BYE", [b"Logging out"]


def imap_config(**overrides: object) -> ImapConfig:
    values: dict[str, object] = {"host": "imap.example.com", "username": USERNAME} | overrides
    return ImapConfig.model_validate(values)


async def imap_source(
    db: AsyncSession, name: str = "Support mailbox", *, password: str = PASSWORD, **config: object
) -> MailSource:
    """A committed active IMAP source on ``imap.example.com``."""
    source = await MailSourceService().create_imap(
        db, name=name, config=imap_config(**config), password=password, actor=None
    )
    await db.commit()
    return source
