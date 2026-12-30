"""The registry check of the conversations leak suite: nothing that can be read or written is left out unnoticed.

``chat_leak_surfaces`` holds the routes as data, ``chat_leak_mcp`` the tools, ``chat_leak_writes`` the writes. Checked
here against the app's router and the MCP registry:

- every GET route of the app is a declared surface, or the walk of ``test_conversation_leaks.py`` can fill it in and
  reads it as people outside and as a member, or it is left out with a reason;
- every write route is in the sweep of the writes or left out with a reason, or its module is known to take nothing of
  a chat, or to take refs, which ``test_conversation_leak_refs.py`` sends;
- every tool of the ``conversations`` toolset and every tool that reads issues, pages, links, search, the calendar or
  the inbox is in the MCP lists, or left out with a reason;
- no list names a route or a tool that is gone.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import Any, get_args, get_type_hints

import pytest

from specivo.main import app
from specivo.mcp.toolsets import CONVERSATIONS, TOOLSETS
from specivo.services.audit_hidden_conversations import ABOUT_RE
from specivo.testing.routes import iter_api_routes
from tests.integration.chat_leak_elsewhere import OTHER_WRITES, REF_WRITES, UNFILLED
from tests.integration.chat_leak_mcp import EXEMPT_TOOLSETS, MCP_EXEMPT, MCP_READS, MCP_WRITES
from tests.integration.chat_leak_surfaces import EXEMPT, NO_CONTROL, SURFACES
from tests.integration.chat_leak_walk import QUERY, REDIRECTS, SHOWN_TO_FEW, walkable
from tests.integration.chat_leak_world import CLIENT_MARKERS, MARKERS, REDACTED
from tests.integration.chat_leak_writes import EXEMPT_WRITES, WRITES
from tests.integration.leak_mcp_harness import tool
from tests.integration.leak_routes import normalise, served_paths, served_routes, served_tools

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DECLARED = {(s.method, normalise(s.path)) for s in SURFACES}
CHAT_WORDS = re.compile(r"conversation|chat|client")


def test_every_read_route_is_declared_walked_or_left_out_with_a_reason() -> None:
    reads = {key for key in served_paths() if key[0] == "GET"}
    assert len(reads) > 400, "the route walk found too few routes: has the router layout changed?"
    walked = {path for path in walkable()}
    unknown = []
    for method, path in sorted(reads, key=lambda key: key[1]):
        key = (method, normalise(path))
        if key in DECLARED or key in EXEMPT or path in walked or path in UNFILLED:
            continue
        unknown.append(path)
    assert not unknown, (
        "Read routes the leak suite cannot reach. Add a Surface to chat_leak_surfaces.SURFACES, a value for the "
        "parameter to ChatLeakWorld.fields(), or a reason to EXEMPT or chat_leak_elsewhere:\n" + "\n".join(unknown)
    )


def test_every_route_the_walk_reads_gets_the_query_it_needs() -> None:
    walked = set(walkable())
    assert not (QUERY.keys() | REDIRECTS.keys() | SHOWN_TO_FEW.keys()) - walked, (
        "entries for routes the walk does not read"
    )
    without = [
        f"{route.path}: {missing}"
        for route in iter_api_routes(app)
        if "GET" in (route.methods or ()) and route.path in walked
        if (missing := _required(route) - QUERY.get(route.path, {}).keys())
    ]
    assert not without, "Routes that answer the walk with 422; add their query to chat_leak_walk.QUERY:\n" + "\n".join(
        without
    )


def _required(route: Any) -> set[str]:
    """The query parameters a request must have, of the route and of its dependencies."""
    found, open_ = set(), [route.original_route.dependant]
    while open_:
        dependant = open_.pop()
        found |= {str(p.alias) for p in dependant.query_params if p.field_info.is_required()}
        open_ += dependant.dependencies
    return found


def test_every_write_is_swept_or_left_out_with_a_reason() -> None:
    routes = {key: module for key, module in served_routes().items() if key[0] != "GET"}
    known = {(w.method, normalise(w.route)) for w in WRITES} | EXEMPT_WRITES.keys()
    unknown = {key: module for key, module in routes.items() if key not in known}
    about_chats = [f"{key} in {module}" for key, module in unknown.items() if CHAT_WORDS.search(f"{key[1]} {module}")]
    assert not about_chats, "Writes about chats without an entry in chat_leak_writes:\n" + "\n".join(about_chats)
    counted = Counter(unknown.values())
    assert counted == OTHER_WRITES | REF_WRITES, (
        "Writes came or went. Look whether a new one takes a ref, an id or a text of a chat, then correct the number "
        "in chat_leak_elsewhere, or add it to chat_leak_writes or test_conversation_leak_refs"
    )


def test_every_rest_write_about_a_chat_or_meeting_is_known_to_the_trail() -> None:
    """Steps of agent sessions are hidden by words in the route (``ABOUT_RE``): a write without one shows to all."""
    clients = {key for key in EXEMPT_WRITES if key[1].startswith("/api/v1/clients/")}
    listed = {(w.method, normalise(w.route)) for w in WRITES} | EXEMPT_WRITES.keys() - clients
    about = {
        key
        for key, module in served_routes().items()
        if key[0] != "GET" and key[1].startswith("/api/") and (key in listed or re.search(ABOUT_RE, module))
    }
    assert len(about) > 80, "too few writes found: have the modules been renamed?"
    missed = sorted(key for key in about if not re.search(ABOUT_RE, key[1]))
    assert not missed, f"the steps of these writes would show to everybody: {missed}"


def test_no_entry_names_a_route_that_is_gone() -> None:
    routes = served_routes().keys()
    known = (*DECLARED, *EXEMPT, *((w.method, normalise(w.route)) for w in WRITES), *EXEMPT_WRITES)
    assert not [key for key in known if key not in routes]
    assert not {("GET", path) for path in UNFILLED} - served_paths().keys()


#: Core tools that read what a chat adds to issues, pages, the graph, search, the calendar and the inbox.
READERS_OF_OTHER_ITEMS = frozenset(
    {
        "specivo_show_issue", "specivo_read_wiki", "specivo_read_wiki_section", "specivo_search", "specivo_get_links",
        "specivo_context_pack", "specivo_notifications", "specivo_agenda", "specivo_who_knows", "specivo_resolve_refs",
    }
)  # fmt: skip


async def test_every_mcp_tool_that_can_tell_of_a_chat_is_called() -> None:
    tools = await served_tools()
    named = {t.tool for t in (*MCP_READS, *MCP_WRITES)} | MCP_EXEMPT.keys()
    assert not named - tools.keys(), "entries for tools that no longer exist"
    assert not (READERS_OF_OTHER_ITEMS | set(TOOLSETS[CONVERSATIONS])) - named
    unread = {name for name in tools if name not in named and tools[name][0] not in EXEMPT_TOOLSETS}
    assert not unread, f"MCP tools with neither an entry nor a reason in chat_leak_mcp: {sorted(unread)}"


def test_every_op_of_a_conversation_tool_is_called() -> None:
    """A new value of ``op`` is a new read or write behind a name the lists know already."""
    world = SimpleNamespace(key="CLK", item_ref="chat:CLK/1", ids=defaultdict(int))
    called: dict[str, set[Any]] = defaultdict(set)
    for entry in (*MCP_READS, *MCP_WRITES):
        if entry.tool in TOOLSETS[CONVERSATIONS]:
            called[entry.tool].add(entry.args(world).get("op", "list"))
    for name in called:
        op = get_type_hints(tool(name)).get("op")
        assert op is None or set(get_args(op)) == called[name], name


def test_every_surface_expects_something_of_a_member() -> None:
    empty = {s.id for s in SURFACES if not (s.shows or s.count or s.absent_for_all or s.flip)}
    assert empty == NO_CONTROL.keys()
    ids = [s.id for s in SURFACES]
    assert len(ids) == len(set(ids)), "duplicate surface ids"
    assert all(why.strip() for why in (*NO_CONTROL.values(), *UNFILLED.values(), *EXEMPT.values()))


def test_each_marker_is_shown_by_some_surface() -> None:
    """A marker no surface shows to a member would be absent for people outside whatever the code did."""
    shown = {token for s in SURFACES for token in s.shows}
    # An account's id takes the right to manage: test_conversation_leaks.py shows it to the author.
    assert {*MARKERS, "client", "client_key"} - shown == {"account"}
    values = [*MARKERS.values(), *CLIENT_MARKERS.values(), REDACTED]
    assert not [(a, b) for a in values for b in values if a != b and a.casefold() in b.casefold()]


def test_no_webhook_event_names_a_chat() -> None:
    """Chats fire no webhook: its payload would reach receivers who may not open a restricted chat."""
    from specivo.schemas.webhook import WebhookEvent

    assert not [e.value for e in WebhookEvent if re.search(r"conversation|chat|passage|client", e.value)]
