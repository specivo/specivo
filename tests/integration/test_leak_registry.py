"""The registry check: a new meetings route or MCP tool without an entry in the leak suite fails the build.

The suite's surfaces are data (``leak_surfaces``, ``leak_writes``, ``leak_mcp``). This module walks the real
routers (every route, with its effective path, as the FastAPI app serves it) and the MCP tool registry and fails
when something that belongs to the meetings area is in none of them:

- a REST or web route is *in the area* when its path names a meeting, passage, excerpt, decision, glossary
  concept, action item, quote or external participant, or its handler lives in a module that does, or in one of
  the modules next to it that show meeting content (links, notifications, search, context pack, who-knows,
  knowledge health, timeline, agenda, calendar, attachments, webhooks);
- a read must be a swept surface (``SURFACES``) or listed with a reason (``EXEMPT_READS``); a write a case of the
  on-behalf-of sweep (``WRITES``) or listed with a reason (``EXEMPT_WRITES``); a web form is covered by its REST
  route;
- every MCP resource, resource template and prompt must be in ``MCP_RESOURCES`` (the MCP sweep reads each);
- an MCP tool is *in the area* when it belongs to the ``meetings`` or ``knowledge`` toolset, its module handles
  meetings or passages, or it is one of the core tools that read what meetings add to issues and pages; it must be
  in ``MCP_READS``, ``MCP_WRITES`` or ``MCP_EXEMPT``.

It also fails for an entry that names no route or tool any more (a renamed route would otherwise drop out of the
sweep silently), and when two lists claim the same route.
"""

from __future__ import annotations

import inspect
import re
import sys

import pytest

from specivo.mcp import server
from specivo.mcp.toolsets import KNOWLEDGE, MEETINGS, TOOLSETS
from specivo.testing.routes import iter_api_routes
from tests.integration.leak_mcp import MCP_EXEMPT, MCP_READS, MCP_RESOURCES, MCP_WRITES
from tests.integration.leak_surfaces import EXEMPT_READS, SURFACES, WEB_FORM_REASON
from tests.integration.leak_writes import EXEMPT_WRITES, WRITES

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PATH_WORDS = re.compile(r"meeting|passage|excerpt|external-participants|decision|glossary|action-item|quote|concept")
MODULE_WORDS = re.compile(r"meeting|passage|excerpt|conversation|decision|glossary|concept|transcript|speech")
#: Modules next to the area that serve meeting content to other items' readers.
ADJACENT_MODULES = frozenset(
    {
        "api.v1.links",
        "api.v1.notifications",
        "api.v1.knowledge_health",
        "api.v1.who_knows",
        "api.v1.timeline",
        "api.v1.search",
        "api.v1.context_pack",
        "api.v1.agenda",
        "api.v1.attachments",
        "api.v1.calendar_feeds",
        "api.v1.webhooks",
        "api.v1.realtime",
        "api.v1.refs",
        "api.v1.link_graph_admin",
        "web.partials.links",
        "web.partials.notifications",
        "web.pages.timeline",
        "web.pages.calendar",
        "web.pages.search",
        "web.pages.notifications",
        "web.pages.calendar_feeds",
        "web.calendar_feeds",
    }
)
#: Single routes outside those modules that show meeting content.
NAMED_ROUTES = frozenset(
    {
        ("GET", "/issue/{}/"),
        ("GET", "/projects/{}/wiki/{}/"),
        ("GET", "/api/v1/projects/{}/wiki/graph/"),
        ("GET", "/projects/{}/graph/"),
        ("GET", "/partials/projects/{}/context/"),
    }
)
#: Core MCP tools that read what meetings add to issues, pages, the graph, the calendar and the inbox.
CORE_READERS = frozenset(
    {"specivo_show_issue", "specivo_read_wiki", "specivo_read_wiki_section", "specivo_search", "specivo_notifications"}
)
MODULE_HITS = re.compile(r"meeting|passage", re.IGNORECASE)


def normalise(path: str) -> str:
    """A route path with every parameter (and its converter) made neutral."""
    return re.sub(r"\{[^}]*\}", "{}", path)


def _routes() -> dict[tuple[str, str], str]:
    """Every (method, path) the app serves, with its handler's module."""
    from specivo.main import app

    out: dict[tuple[str, str], str] = {}
    for route in iter_api_routes(app):
        module = route.original_route.endpoint.__module__.removeprefix("specivo.")
        for method in route.methods:
            if method not in ("HEAD", "OPTIONS"):
                out[(method, normalise(route.path))] = module
    return out


def _in_area(method: str, path: str, module: str) -> bool:
    return bool(
        PATH_WORDS.search(path)
        or MODULE_WORDS.search(module)
        or module in ADJACENT_MODULES
        or (method, path) in NAMED_ROUTES
    )


SWEPT = {(s.method, normalise(s.path)): s.id for s in SURFACES}
WRITTEN = {(w.method, normalise(w.route)): w.id for w in WRITES}
EXEMPT_R = {(m, normalise(p)): why for (m, p), why in EXEMPT_READS.items()}
EXEMPT_W = {(m, normalise(p)): why for (m, p), why in EXEMPT_WRITES.items()}


def test_every_route_of_the_meetings_area_is_swept_or_exempt() -> None:
    routes = _routes()
    assert len(routes) > 700, "the route walk found too few routes: has the router layout changed?"
    missing: list[str] = []
    for (method, path), module in sorted(routes.items(), key=lambda item: (item[0][1], item[0][0])):
        if not _in_area(method, path, module):
            continue
        key = (method, path)
        if method == "GET":
            known = key in SWEPT or key in EXEMPT_R
        elif module.startswith("web."):
            known = True  # a web form: covered by its REST route (see test_web_forms_...)
        else:
            known = key in WRITTEN or key in EXEMPT_W or key in EXEMPT_R or key in SWEPT
        if not known:
            missing.append(f"{method} {path}  ({module})")
    assert not missing, (
        "A route of the meetings area has no entry in the leak suite. Add a Surface to leak_surfaces.SURFACES "
        "(a read), a WriteCase to leak_writes.WRITES (a write), or an exemption with a reason:\n" + "\n".join(missing)
    )


def test_the_area_holds_the_routes_the_sweep_depends_on() -> None:
    """The walk finds enough of the area: guards the module and path rules against matching nothing."""
    routes = _routes()
    area = [key for key, module in routes.items() if _in_area(*key, module)]
    assert len(area) > 150, len(area)
    for needed in (
        ("GET", "/api/v1/projects/{}/meetings/{}/"),
        ("POST", "/api/v1/projects/{}/meetings/{}/passage-links/"),
    ):
        assert needed in routes, needed


def test_no_entry_names_a_route_that_is_gone() -> None:
    routes = _routes()
    stale = [
        f"{kind} {method} {path}"
        for kind, entries in (
            ("surface", SWEPT),
            ("write", WRITTEN),
            ("exempt read", EXEMPT_R),
            ("exempt write", EXEMPT_W),
        )
        for method, path in entries
        if (method, path) not in routes
    ]
    assert not stale, "Entries for routes that no longer exist (renamed or removed?):\n" + "\n".join(stale)


def test_no_route_is_claimed_by_two_lists() -> None:
    lists = {"swept": set(SWEPT), "written": set(WRITTEN), "exempt read": set(EXEMPT_R), "exempt write": set(EXEMPT_W)}
    names = list(lists)
    clashes = [
        f"{a} / {b}: {sorted(lists[a] & lists[b])}"
        for i, a in enumerate(names)
        for b in names[i + 1 :]
        if lists[a] & lists[b]
    ]
    # A write case and a surface may share a path with another method; a (method, path) in two lists is a mistake.
    assert not clashes, "\n".join(clashes)


def test_every_exemption_has_a_reason() -> None:
    assert all(why.strip() for why in (*EXEMPT_READS.values(), *EXEMPT_WRITES.values(), *MCP_EXEMPT.values()))
    assert WEB_FORM_REASON


def test_web_forms_of_the_area_post_to_a_page_not_to_the_api() -> None:
    """Web forms are covered by their REST routes only because a browser session is the only way into them."""
    routes = _routes()
    forms = [
        (m, p)
        for (m, p), module in routes.items()
        if module.startswith("web.") and m != "GET" and _in_area(m, p, module)
    ]
    assert forms, "no web form found"
    offenders = [f"{m} {p}" for m, p in forms if p.startswith("/api/")]
    assert not offenders, offenders


async def _tools() -> dict[str, tuple[str, str]]:
    """Every registered MCP tool: its toolset and the module that defines it."""
    toolset_of = {tool: name for name, tools in TOOLSETS.items() for tool in tools}
    registered = {t.name for t in await server.mcp.list_tools()}
    out: dict[str, tuple[str, str]] = {}
    for name in registered:
        fn = server.mcp._tool_manager.get_tool(name).fn
        out[name] = (toolset_of.get(name, "?"), fn.__module__)
    return out


def _handles_meetings(module: str) -> bool:
    try:
        return bool(MODULE_HITS.search(inspect.getsource(sys.modules[module])))
    except KeyError, OSError, TypeError:
        return False


async def test_every_mcp_tool_of_the_meetings_area_is_swept_or_exempt() -> None:
    tools = await _tools()
    assert len(tools) > 80, "the tool registry looks short"
    known = {t.tool for t in MCP_READS} | {t.tool for t in MCP_WRITES} | set(MCP_EXEMPT)
    missing = sorted(
        name
        for name, (toolset, module) in tools.items()
        if (toolset in (MEETINGS, KNOWLEDGE) or name in CORE_READERS or _handles_meetings(module)) and name not in known
    )
    assert not missing, (
        "An MCP tool of the meetings area has no entry in the leak suite. Add a McpRead or McpWrite to "
        "leak_mcp, or an exemption with a reason:\n" + "\n".join(missing)
    )


async def test_no_mcp_entry_names_a_tool_that_is_gone() -> None:
    tools = await _tools()
    named = {t.tool for t in MCP_READS} | {t.tool for t in MCP_WRITES} | set(MCP_EXEMPT)
    assert not (named - tools.keys()), sorted(named - tools.keys())


async def test_every_mcp_resource_and_prompt_is_swept() -> None:
    """Resources, resource templates and prompts reach the client like tools: each is read by the MCP sweep."""
    listed = {
        *(str(r.uri) for r in await server.mcp.list_resources()),
        *(t.uri_template for t in await server.mcp.list_resource_templates()),
        *(p.name for p in await server.mcp.list_prompts()),
    }
    assert listed, "no MCP resource found: has the registration changed?"
    known = {entry.id for entry in MCP_RESOURCES}
    assert not listed - known, (
        "An MCP resource or prompt has no entry in the leak suite. Add a McpResource to leak_mcp.MCP_RESOURCES:\n"
        + "\n".join(sorted(listed - known))
    )
    assert not known - listed, f"entries for resources that no longer exist: {sorted(known - listed)}"


def test_the_sweep_has_the_surfaces_the_leak_test_plan_names() -> None:
    """Spot guard: the lists of surfaces and tools stay as long as the test plan's list."""
    assert len(SURFACES) >= 80, len(SURFACES)
    assert len(WRITES) >= 35, len(WRITES)
    assert len(MCP_READS) >= 20 and len(MCP_WRITES) >= 8
    ids = [s.id for s in SURFACES]
    assert len(ids) == len(set(ids)), "duplicate surface ids"


def test_every_surface_expects_something_of_the_reader_who_may_open_the_meeting() -> None:
    """Shallow-test trap: a surface with no ``shows``, ``count`` or ``binary`` proves nothing for the allowed reader."""
    empty = [
        s.id
        for s in SURFACES
        if not (s.shows or s.count or s.binary or s.refuses_all or s.absent_for_all or s.flip)
        and s.id not in NO_CONTROL
    ]
    assert not empty, f"surfaces with no positive control: {empty}"


#: Surfaces that serve nothing of the meeting even to a participant, so only the absence is checked, with why.
NO_CONTROL = {
    "web.meetings.speaker_people": "manage_meetings only; the author's answer is the person list",
    "web.series.topics": "an editor's topic list",
    "links.stats": "counts only; the manager who may call it is a non-reader (like_without: equal to no meeting)",
    "web.graph": "a shell page: its data comes from links.project",
    "web.timeline": "a shell page: its data comes from timeline",
    "timeline": "dated issues only: no meeting is dated there",
    "web.issue_mentions": "text mentions of the issue; no meeting is among them",
    "web.wiki_backlinks": "pages that link here; meetings are not backlinks",
    "glossary.match_count": "needs manage_glossary; the hidden manager holds it",
    "web.glossary.match_count": "needs manage_glossary",
}


def test_no_webhook_event_names_a_meeting() -> None:
    """Meetings fire no webhook: a payload would reach subscribers who may not open a restricted meeting."""
    from specivo.schemas.webhook import WebhookEvent

    named = [event.value for event in WebhookEvent if re.search(r"meeting|passage|excerpt|transcript", event.value)]
    assert not named, (
        f"webhook events {named} carry meeting content: add the visibility filter and a leak test first, "
        "then remove this guard"
    )
