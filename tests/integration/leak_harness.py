"""The runner of the leak sweep: one surface, one reader, one verdict.

A *surface* (:class:`Surface`) is one read path of the product, written as data: the request, what a reader who
may open the restricted item must get (the "positive control": canary strings, a count) and what everyone else
must get. :func:`check` runs a surface for every reader of a source and returns the broken expectations as
lines, so one run reports every leak instead of stopping at the first.

Rules the runner applies to every surface:

- a reader who may not open the item gets no canary string anywhere in the body (not only no row);
- the same call for a reader who may open it shows what the surface declares (so a query that returns nothing
  to everyone cannot pass);
- a count differs by exactly what the restricted item contributes: ``delta`` against the allowed reader, or
  ``hidden_count`` as an absolute number;
- ``missing=True``: the refusal is the answer a missing item gets (same status, same body once the number is
  normalised), so an existing restricted item cannot be told from one that is not there;
- ``like_without=True``: a reader who may not open the item gets, byte for byte, what they get once the restricted
  meetings are deleted (counts and numbers included); with ``flip=True`` the positive control is that making the
  meetings visible to the project changes some such reader's answer (the item does reach the surface);
- ``refuses_all``: the surface never serves the item, not even to a participant (the generic attachment routes);
- the strings in :data:`NEVER` (redacted words) are in no body at all.

The runner knows no kind of item: a world is anything that has the members of :class:`LeakWorld` (the restricted
meeting of ``leak_world``, the restricted chats of ``chat_leak_world``).
"""

from __future__ import annotations

import html
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import unquote

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import UpdateBase

from specivo.models.user import User
from tests.integration.leak_world import OPEN_MARKER, Reader, cookies_of
from tests.integration.meeting_world import World

MISSING_NUMBER = 999_999
#: What a refusal (or a missing page) may answer with, for a reader who may not open the item.
REFUSALS = (200, 301, 302, 303, 307, 308, 401, 403, 404, 422)


class LeakWorld(Protocol):
    """What the runner asks of a world: restricted items, their marker strings, and the people who read."""

    world: World
    #: The number of the restricted item in its project.
    number: int
    users: dict[str, User]
    feeds: dict[str, str]
    notifications: dict[str, int]
    db: AsyncSession | None

    @property
    def markers(self) -> Mapping[str, str]:
        """The marker strings by the token a surface names them with."""

    @property
    def item_ref(self) -> str: ...

    @property
    def forbidden(self) -> tuple[str, ...]: ...

    def fields(self) -> dict[str, Any]: ...

    def removal(self) -> Sequence[UpdateBase]:
        """Statements that delete the restricted items, with what core keeps about them."""

    def opening(self) -> Sequence[UpdateBase]:
        """Statements that open the restricted items to the whole project."""


@dataclass(frozen=True)
class Surface:
    """One read surface of the product.

    ``path`` and the values of ``params`` are ``str.format`` templates over ``fields()`` of the world.
    ``shows`` lists what a reader who may open the item must see in the body: keys of the world's ``markers``,
    ``open`` (the marker of the visible issue and page), ``ref`` (the item's ref) or ``lit:<text>``.
    """

    id: str
    kind: Literal["api", "web", "ics"]
    path: str
    method: str = "GET"
    params: dict[str, str] | None = None
    shows: tuple[str, ...] = ()
    count: str | None = None
    delta: int | None = None
    hidden_count: int = 0
    missing: bool = False
    refuses_all: bool = False
    binary: bool = False
    absent_for_all: bool = False
    lenient: bool = False
    skip_readers: tuple[str, ...] = ()
    files: bool = False
    note: str = ""
    allowed_status: tuple[int, ...] = (200,)
    #: Readers who may open the item but lack the permission the surface needs: 403 is their answer.
    soft_readers: tuple[str, ...] = ()
    #: The request names the meeting's ref itself, so its 404 may echo it.
    echoes_ref: bool = False
    #: A hidden reader's answer equals their answer once the restricted meetings are deleted.
    like_without: bool = False
    #: The positive control of ``like_without``: the meetings made visible to the project change an answer.
    flip: bool = False

    @property
    def label(self) -> str:
        return f"{self.kind}:{self.method} {self.path}"


def expand(text: str, fields: dict[str, Any]) -> str:
    return text.format(**fields)


def wanted(token: str, cw: LeakWorld) -> str:
    """The string a ``shows`` token stands for."""
    if token == "open":
        return OPEN_MARKER
    if token == "ref":
        return cw.item_ref
    if token.startswith("lit:"):
        return token[4:]
    return cw.markers[token]


def extract_count(resp: Response, path: str) -> int | None:
    """The count a ``count`` path names in a JSON body (a list counts its items); ``None`` when absent.

    Of a page: ``re:`` with a pattern whose group is the number, or ``times:`` with a text whose occurrences count.
    """
    if path.startswith("times:"):
        return resp.text.count(path.removeprefix("times:"))
    if path.startswith("re:"):
        found = re.search(path.removeprefix("re:"), resp.text, re.S)
        return int(found.group(1)) if found else None
    try:
        node: Any = resp.json()
    except ValueError:
        return None
    for part in [p for p in path.split(".") if p and p != "$"]:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    if isinstance(node, list):
        return len(node)
    return int(node) if isinstance(node, int) else None


def _normalise(resp: Response, number: int) -> tuple[int, str]:
    """Status and body with the item's number and the moment of the request (a time with microseconds) made neutral."""
    text = re.sub(rf"/{number}(?![0-9])", "/N", resp.text)
    return resp.status_code, steady(text)


def steady(text: str) -> str:
    """The text without what differs between two equal requests: the moment, an age, and a page's one-time tokens."""
    text = re.sub(r"\bjust now\b|\b\d+ min(ute)?s? ago\b", "AGO", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}", "NOW", text)
    return re.sub(r"""((?:nonce|csrf[a-z_-]*"\s+(?:content|value))=")[^"]*""", r"\1ONCE", text)


#: How long something has waited, as the pages say it: ``4 h 20 min``, ``4 h`` or ``20 min``.
_WAITED = re.compile(r"\b(?:(\d+) h(?: (\d+) min)?|(\d+) min)\b")


def _waits(text: str) -> list[int]:
    return [int(h or 0) * 60 + int(m or alone or 0) for h, m, alone in _WAITED.findall(text)]


def alike(mine: str, theirs: str) -> bool:
    """Whether two answers are equal, given that a minute or two may have passed between them."""
    a, b = steady(mine), steady(theirs)
    if _WAITED.sub("WAITED", a) != _WAITED.sub("WAITED", b):
        return False
    return all(abs(x - y) <= 2 for x, y in zip(_waits(a), _waits(b), strict=True))


async def request(
    client: AsyncClient, cw: LeakWorld, reader: Reader, surface: Surface, *, number: int | None = None
) -> Response | None:
    """The surface as *reader*; ``None`` when the reader cannot make this kind of request."""
    fields = cw.fields()
    fields["notification"] = cw.notifications.get(reader.who or "", 0)
    if number is not None:
        fields["n"] = fields["mn"] = fields["request"] = number
    if surface.kind == "web" and not reader.web:
        return None
    if surface.kind != "web" and not reader.api:
        return None
    if surface.kind == "ics":
        token = cw.feeds.get(reader.who or "")
        if token is None:
            return None
        return await client.get(f"/calendar/feeds/{token}.ics")
    path = expand(surface.path, fields)
    params = {k: expand(v, fields) for k, v in (surface.params or {}).items()} or None
    headers: dict[str, str] = {}
    cookies: dict[str, str] = {}
    if reader.who is not None and surface.kind == "api":
        headers["Authorization"] = f"Bearer {cw.world.keys[reader.who]}"
    elif reader.who is not None:
        cookies = cookies_of(cw.users[reader.who])
    kwargs: dict[str, Any] = {"headers": headers, "cookies": cookies, "params": params, "follow_redirects": False}
    if surface.files:
        kwargs["files"] = {"file": ("call.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello there.\n", "text/vtt")}
    return await client.request(surface.method, path, **kwargs)


def as_read(text: str) -> str:
    """The text as somebody reads it: without the marks of a search hit and the folds of a calendar file.

    Both cut a string in two (``<mark>CANARY</mark>-TITLE``), which a search for the whole string would miss, as it
    would one written with entities or as part of an address (``chat%3AKEY``).
    """
    return unquote(html.unescape(re.sub(r"</?mark[^>]*>|&lt;/?mark&gt;|\r?\n[ \t](?=\S)", "", text)))


async def check(
    client: AsyncClient, cw: LeakWorld, surface: Surface, readers: tuple[Reader, ...], never: tuple[str, ...] = ()
) -> list[str]:
    """Run *surface* for every reader; the broken expectations, one line each."""
    problems: list[str] = []
    forbidden = (*(f for f in cw.forbidden if not (surface.echoes_ref and f == cw.item_ref)), *never)
    responses: dict[str, Response] = {}
    for reader in readers:
        if reader.named(surface.skip_readers):
            continue
        resp = await request(client, cw, reader, surface)
        if resp is None:
            continue
        responses[reader.name] = resp
        where = f"[{surface.id}] {reader.name}"
        for text in never:
            if text.casefold() in as_read(resp.text).casefold():
                problems.append(f"{where}: redacted text {text!r} in the body")
        if not reader.controls:
            continue
        if surface.absent_for_all or surface.refuses_all or not reader.may_open:
            problems += _refused(cw, surface, reader, resp, forbidden, where)
        elif reader.named(surface.soft_readers) and resp.status_code == 403:
            problems += _refused(cw, surface, reader, resp, forbidden, where)
        else:
            problems += _served(cw, surface, resp, where)
    problems += _counts(cw, surface, readers, responses)
    if surface.like_without:
        problems += await _like_without(client, cw, surface, readers, responses)
    if surface.missing:
        problems += await _like_missing(client, cw, surface, readers, responses)
    return problems


def _refused(
    cw: LeakWorld, surface: Surface, reader: Reader, resp: Response, forbidden: tuple[str, ...], where: str
) -> list[str]:
    problems = []
    if resp.status_code not in REFUSALS and not surface.lenient:
        problems.append(f"{where}: status {resp.status_code}, expected a refusal or an empty answer")
    if resp.status_code >= 500:
        problems.append(f"{where}: server error {resp.status_code}")
    if surface.refuses_all and resp.status_code not in (401, 403, 404):
        problems.append(f"{where}: served ({resp.status_code}) but the surface must refuse everyone")
    body = as_read(resp.text).casefold()  # some stores keep names casefolded (series speaker memory)
    for text in forbidden:
        if text.casefold() in body:
            problems.append(f"{where}: {text!r} in the body ({resp.status_code})")
    for text in forbidden:
        if text in "".join(f"{k}: {v}" for k, v in resp.headers.items()):
            problems.append(f"{where}: {text!r} in a header")
    return problems


def _served(cw: LeakWorld, surface: Surface, resp: Response, where: str) -> list[str]:
    problems = []
    if resp.status_code not in surface.allowed_status and not surface.lenient:
        return [f"{where}: status {resp.status_code}, expected {surface.allowed_status}: {resp.text[:200]}"]
    if surface.lenient and resp.status_code >= 500:
        return [f"{where}: server error {resp.status_code}"]
    if surface.binary:
        if not resp.content:
            problems.append(f"{where}: empty body")
        return problems
    body = as_read(resp.text)
    for token in surface.shows:
        if wanted(token, cw) not in body:
            problems.append(f"{where}: {wanted(token, cw)!r} missing from the body (positive control)")
    return problems


def _counts(cw: LeakWorld, surface: Surface, readers: tuple[Reader, ...], responses: dict[str, Response]) -> list[str]:
    if surface.count is None:
        return []
    problems: list[str] = []
    allowed = {
        r.name: extract_count(responses[r.name], surface.count)
        for r in readers
        if r.may_open and r.controls and r.name in responses and responses[r.name].status_code == 200
    }
    if not allowed or any(v is None for v in allowed.values()):
        return [f"[{surface.id}] no count {surface.count!r} for the readers who may open the item: {allowed}"]
    counts = {v for v in allowed.values() if v is not None}
    base = max(counts)
    if base == 0 or (surface.delta is not None and base < surface.delta):
        problems.append(f"[{surface.id}] the readers who may open the item count {base}: no positive control")
    for reader in readers:
        resp = responses.get(reader.name)
        if reader.may_open or resp is None or resp.status_code != 200:
            continue
        got = extract_count(resp, surface.count)
        expected = base - surface.delta if surface.delta is not None else surface.hidden_count
        if got != expected:
            problems.append(f"[{surface.id}] {reader.name}: count {got}, expected {expected} (allowed {base})")
    return problems


async def _like_missing(
    client: AsyncClient, cw: LeakWorld, surface: Surface, readers: tuple[Reader, ...], responses: dict[str, Response]
) -> list[str]:
    problems: list[str] = []
    for reader in readers:
        resp = responses.get(reader.name)
        if reader.may_open or resp is None:
            continue
        gone = await request(client, cw, reader, surface, number=MISSING_NUMBER)
        if gone is None:
            continue
        mine, theirs = _normalise(resp, cw.number), _normalise(gone, MISSING_NUMBER)
        if mine != theirs:
            problems.append(
                f"[{surface.id}] {reader.name}: the refusal differs from a missing item's: "
                f"{mine[0]} {mine[1][:120]!r} vs {theirs[0]} {theirs[1][:120]!r}"
            )
    return problems


@asynccontextmanager
async def changed(cw: LeakWorld, changes: Sequence[UpdateBase]) -> AsyncIterator[None]:
    """*changes* (statements over the restricted items) are made for the block, then undone.

    They run in a savepoint of the test's session, around the requests (which run on the same connection).
    """
    assert cw.db is not None, "the canary world has no session"
    savepoint = await cw.db.begin_nested()
    try:
        for change in changes:
            # Not synchronised into the session: the rollback must leave no changed object behind.
            await cw.db.execute(change.execution_options(synchronize_session=False))
        yield
    finally:
        await savepoint.rollback()


async def _answers_after(
    client: AsyncClient,
    cw: LeakWorld,
    surface: Surface,
    readers: list[Reader],
    changes: Sequence[UpdateBase],
) -> dict[str, Response]:
    """What *readers* get once *changes* are made."""
    async with changed(cw, changes):
        out = {}
        for reader in readers:
            resp = await request(client, cw, reader, surface)
            if resp is not None:
                out[reader.name] = resp
        return out


async def _like_without(
    client: AsyncClient, cw: LeakWorld, surface: Surface, readers: tuple[Reader, ...], responses: dict[str, Response]
) -> list[str]:
    hidden = [r for r in readers if not r.may_open and r.controls and r.name in responses]
    gone = await _answers_after(client, cw, surface, hidden, cw.removal())
    problems = []
    for reader in hidden:
        mine, theirs = responses[reader.name], gone.get(reader.name)
        if theirs is None or mine.status_code != theirs.status_code or not alike(mine.text, theirs.text):
            after = (theirs.status_code, theirs.text[:200]) if theirs is not None else None
            problems.append(
                f"[{surface.id}] {reader.name}: differs from the answer without the item: "
                f"{mine.status_code} {mine.text[:200]!r} vs {after!r}"
            )
    if surface.flip:
        opened = await _answers_after(client, cw, surface, hidden, cw.opening())
        if all(opened[r.name].text == responses[r.name].text for r in hidden if r.name in opened):
            problems.append(f"[{surface.id}] made visible, the items change no answer: no positive control")
    return problems


def report(problems: list[str]) -> str:
    """The failure message of a sweep: every broken expectation."""
    return f"{len(problems)} leak-sweep problems:\n" + "\n".join(problems)


__all__ = ["MISSING_NUMBER", "LeakWorld", "Surface", "alike", "check", "report"]
