"""The walk over every read route that is no declared surface of the conversations leak suite.

Not a test module. Each GET route whose path parameters the world has values for is read

- as a few readers outside: no marker may be in the answer, and it is the answer they get once the chats are gone;
- as somebody who may read the route (:func:`_insiders`): one of them gets a success, so that the route was really read.
  A route that shows them a marker does tell of chats, and has to be declared in ``chat_leak_surfaces.SURFACES`` with
  what it shows and counts, unless only the bot or an administrator reads it (:data:`SHOWN_TO_FEW`).
"""

from __future__ import annotations

import re

from httpx import AsyncClient, Response

from tests.integration.chat_leak_elsewhere import UNFILLED
from tests.integration.chat_leak_surfaces import EXEMPT, SURFACES
from tests.integration.chat_leak_world import READERS, REDACTED, ChatLeakWorld
from tests.integration.leak_harness import Surface, alike, as_read, changed, request, steady
from tests.integration.leak_routes import normalise, served_paths
from tests.integration.leak_world import Reader

#: The world's value for a path parameter, as a template over ``ChatLeakWorld.fields()``.
VALUES: dict[str, str] = {
    "project_key": "{key}",
    "issue_ref": "{issue}",
    "slug": "{wiki}",
    "number": "{n}",
    "client_key": "{client_key}",
    "source_id": "{source}",
    "external_chat_id": "{external_chat}",
    "request_id": "{request}",
    "participant_id": "{participant}",
    "notification_id": "{notification}",
    "version_num": "1",
    "ref": "{issue}",
}
#: What a route needs in its query, as templates.
QUERY: dict[str, dict[str, str]] = {
    "/api/v1/issues/autocomplete/": {"q": "CHATMARK"},
    "/api/v1/projects/{project_key}/issues/similar/": {"q": "CHATMARK"},
    "/api/v1/users/autocomplete/": {"q": "CHATMARK"},
    "/api/v1/projects/{project_key}/glossary/match-count/": {"term": "CHATMARK"},
    "/api/v1/admin/ai-model-prices/history/": {"provider": "acme", "model": "acme-1"},
    "/api/v1/admin/ai-model-prices/resolve/": {"model": "acme-1"},
    "/partials/issues/table/": {"project_key": "{key}"},
    "/partials/links/targets/": {"ref": "{issue}", "q": "CHATMARK"},
}
#: Routes that answer with a redirect, and where to.
REDIRECTS: dict[str, str] = {
    "/admin/conversations/": "the list of sources",
    "/projects/{project_key}/wiki/": "the home page of the wiki",
}
#: Routes that name chats to the bot that brings them or to administrators, who may open every chat, and to nobody else.
SHOWN_TO_FEW: dict[str, str] = {
    "/api/v1/conversation-sources/{source_id}/chats/": "the source's bot, which sent them",
    "/admin/conversations/erasure/people/": "administrators choosing whose data to erase",
}
#: Who walks: a manager and a plain project member outside, one with the missing right, an agent of the member, and an
#: account that is not the bot of the source.
OUTSIDE = ("manager", "project_member", "no_view", "agent_for_project_member", "autonomous_outside")


def _insiders(path: str) -> list[Reader]:
    """Who may read the route: a member of the chat or the bot of its source, or else an administrator."""
    admin, author = (next(r for r in READERS if r.name == name) for name in ("admin", "author"))
    if path.startswith("/api/v1/conversation-sources/"):
        return [Reader("bot", "bot", True, web=False), admin]
    return [author, admin]


def parameters(path: str) -> set[str]:
    return {name.split(":")[0] for name in re.findall(r"\{([^}]*)\}", path)}


def _filled(path: str) -> str:
    """The route with its parameters as templates; ``{key}`` is a client on client pages, a project elsewhere."""
    key = "{client_key}" if path.startswith("/clients/") else "{key}"

    def value(found: re.Match[str]) -> str:
        name = found.group(1).split(":")[0]
        return key if name == "key" else VALUES[name]

    return re.sub(r"\{([^}]*)\}", value, path)


def walkable() -> list[str]:
    """The declared paths of the read routes the walk reads, in order."""
    declared = {(s.method, normalise(s.path)) for s in SURFACES} | EXEMPT.keys()
    return sorted(
        path
        for method, path in served_paths()
        if method == "GET"
        and (method, normalise(path)) not in declared
        and path not in UNFILLED
        and parameters(path) <= {*VALUES, "key"}
    )


def _surface(path: str) -> Surface:
    return Surface(path, "api" if path.startswith("/api/") else "web", _filled(path), params=QUERY.get(path))


def _told(cw: ChatLeakWorld, text: str) -> list[str]:
    body = as_read(text).casefold()
    return [m for m in (*cw.forbidden, REDACTED) if m.casefold() in body]


async def walk(client: AsyncClient, cw: ChatLeakWorld, paths: list[str]) -> list[str]:
    """What is wrong with *paths*, one line each; see the module docstring."""
    problems = []
    for path in paths:
        problems += await _read_inside(client, cw, path)
    before = await _read_outside(client, cw, paths)
    async with changed(cw, cw.removal()):
        without = await _read_outside(client, cw, paths)
    for (path, name), resp in before.items():
        where = f"{path} as {name} ({resp.status_code})"
        if resp.status_code >= 500:
            problems.append(f"{where}: server error")
        if told := _told(cw, resp.text):
            problems.append(f"{where}: LEAK of {told}")
        after = without[path, name]
        if resp.status_code != after.status_code or not alike(resp.text, after.text):
            problems.append(f"{where}: differs from the answer without the chats: {_first_change(resp, after)}")
    return problems


async def _read_inside(client: AsyncClient, cw: ChatLeakWorld, path: str) -> list[str]:
    for reader in _insiders(path):
        resp = await request(client, cw, reader, _surface(path))
        if resp is None or not (resp.is_success or path in REDIRECTS):
            continue
        where = f"{path} as {reader.name} ({resp.status_code})"
        told = _told(cw, resp.text)
        if REDACTED in told:
            return [f"{where}: shows hidden words"]
        if told and path not in SHOWN_TO_FEW:
            return [f"{where}: shows {told}: declare a Surface in chat_leak_surfaces"]
        return []
    return [f"{path}: read by nobody: give it a value or a query, or a reason in chat_leak_elsewhere"]


async def _read_outside(client: AsyncClient, cw: ChatLeakWorld, paths: list[str]) -> dict[tuple[str, str], Response]:
    readers = [r for r in READERS if r.name in OUTSIDE]
    answers = {}
    for path in paths:
        for reader in readers:
            resp = await request(client, cw, reader, _surface(path))
            if resp is not None:
                answers[path, reader.name] = resp
    return answers


def _first_change(mine: Response, theirs: Response) -> str:
    a, b = steady(mine.text), steady(theirs.text)
    at = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    return (
        f"{mine.status_code} {a[max(0, at - 60) : at + 80]!r} vs {theirs.status_code} {b[max(0, at - 60) : at + 80]!r}"
    )
