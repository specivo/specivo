"""Every graph read of the visibility sweep, as one function that answers the body text of the response.

Not a test module. A read is ``async def read(ctx) -> str``: it signs in as ``ctx.who`` (REST and web
pages: a login token; MCP tools: the person's API key) and answers the whole response, errors included,
so a leak in an error message is caught as well as one in a result. ``READS`` names them; the sweep module
lists them in its docstring and checks that list against the routers and the MCP tool registry.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from httpx import AsyncClient
from mcp.server.mcpserver.exceptions import ToolError

from specivo.mcp.register.knowledge import (
    specivo_decisions,
    specivo_glossary,
    specivo_knowledge_report,
    specivo_who_knows,
)
from specivo.mcp.register.links import specivo_context_pack, specivo_get_links
from specivo.mcp.register.search import specivo_search
from tests.integration.graph_sweep_world import Sweep
from tests.integration.link_review_helpers import use_browser
from tests.integration.mcp_meeting_world import call as mcp_call


@dataclass
class Ctx:
    """One read: who reads, in which project, and the items of that project to ask about."""

    client: AsyncClient
    sweep: Sweep
    who: str
    key: str  # the project
    issue: str  # an issue of the project that links onward
    page: str  # a wiki page ref of the project (``wiki:KEY/slug``)
    concept: int  # the glossary concept "Ledger" of the project

    @property
    def slug(self) -> str:
        return self.page.split("/", 1)[1]


Read = Callable[[Ctx], Awaitable[str]]


async def _rest(ctx: Ctx, url: str, **params: Any) -> str:
    await use_browser(ctx.client, ctx.sweep.world.user(ctx.who))
    resp = await ctx.client.get(url, params=params or None)
    assert resp.status_code in (200, 403, 404), f"{url}: {resp.status_code} {resp.text}"
    return f"{resp.status_code} {resp.text}"


async def _tool(ctx: Ctx, tool: Any, **kwargs: Any) -> str:
    try:
        return await mcp_call(ctx.sweep.world, ctx.who, tool, **kwargs)
    except ToolError as exc:
        return f"error: {exc}"


def _api(ctx: Ctx) -> str:
    return f"/api/v1/projects/{ctx.key}"


# -- REST: the link graph --------------------------------------------------------------------------------------


async def links_issue(ctx: Ctx) -> str:
    return await _rest(ctx, f"/api/v1/issues/{ctx.issue}/links/", depth=2)


async def links_wiki_page(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/wiki/{ctx.slug}/links/", depth=2)


async def links_any_node(ctx: Ctx) -> str:
    return await _rest(ctx, "/api/v1/links/", ref=ctx.issue, depth=2)


async def links_person_hub(ctx: Ctx) -> str:
    login = ctx.sweep.world.user("manager" if ctx.key == ctx.sweep.p else "scoped").login
    return await _rest(ctx, "/api/v1/links/", ref=f"user:{login}", depth=2)


async def links_project(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/links/")


async def links_since(ctx: Ctx) -> str:
    return await _rest(ctx, f"/api/v1/issues/{ctx.issue}/links/", depth=2, since="2000-01-01")


async def links_as_of(ctx: Ctx) -> str:
    return await _rest(ctx, f"/api/v1/issues/{ctx.issue}/links/", depth=2, as_of="2100-01-01")


async def links_project_window(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/links/", until="2100-01-01")


async def who_knows_ref(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/who-knows/", ref=ctx.issue)


async def who_knows_topic(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/who-knows/", q="ledger")


async def context_pack_issue(ctx: Ctx) -> str:
    return await _rest(ctx, "/api/v1/context-pack/", ref=ctx.issue)


async def context_pack_page(ctx: Ctx) -> str:
    return await _rest(ctx, "/api/v1/context-pack/", ref=ctx.page)


async def context_pack_as_of(ctx: Ctx) -> str:
    return await _rest(ctx, "/api/v1/context-pack/", ref=ctx.issue, as_of="2100-01-01")


async def glossary_list(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/glossary/")


async def glossary_concept(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/glossary/{ctx.concept}/")


async def glossary_mentions(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/glossary/{ctx.concept}/mentions/")


async def glossary_match_count(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/glossary/match-count/", term="ledger")


async def partial_link_targets(ctx: Ctx) -> str:
    """The "Add link" autocomplete: issues by subject, for a reader who opens a page's Links block."""
    return await _rest(ctx, "/partials/links/targets/", ref=ctx.page, q="ledger")


async def decisions_list(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/decisions/")


async def decisions_detail(ctx: Ctx) -> str:
    number = 2 if ctx.key == ctx.sweep.p else 1
    return await _rest(ctx, f"{_api(ctx)}/decisions/{number}/")


async def knowledge_report(ctx: Ctx) -> str:
    return await _rest(ctx, f"{_api(ctx)}/knowledge-report/")


# -- Web pages and partials --------------------------------------------------------------------------------------


async def page_glossary_list(ctx: Ctx) -> str:
    return await _rest(ctx, f"/projects/{ctx.key}/glossary/")


async def page_glossary_concept(ctx: Ctx) -> str:
    return await _rest(ctx, f"/projects/{ctx.key}/glossary/{ctx.concept}/")


async def page_glossary_mentions(ctx: Ctx) -> str:
    return await _rest(ctx, f"/projects/{ctx.key}/glossary/{ctx.concept}/mentions/", source="issue", page=1)


async def page_glossary_match_count(ctx: Ctx) -> str:
    return await _rest(ctx, f"/projects/{ctx.key}/glossary/match-count/", term="ledger")


async def page_decisions_list(ctx: Ctx) -> str:
    return await _rest(ctx, f"/projects/{ctx.key}/decisions/")


async def page_decision(ctx: Ctx) -> str:
    number = 2 if ctx.key == ctx.sweep.p else 1
    return await _rest(ctx, f"/projects/{ctx.key}/decisions/{number}/")


async def partial_issue_mentions(ctx: Ctx) -> str:
    return await _rest(ctx, f"/partials/issues/{ctx.issue}/mentions/")


async def partial_wiki_backlinks(ctx: Ctx) -> str:
    return await _rest(ctx, f"/partials/projects/{ctx.key}/wiki/{ctx.slug}/backlinks/")


async def partial_issue_suggestions(ctx: Ctx) -> str:
    return await _rest(ctx, f"/partials/issues/{ctx.issue}/suggestions/")


async def partial_wiki_suggestions(ctx: Ctx) -> str:
    return await _rest(ctx, f"/partials/projects/{ctx.key}/wiki/{ctx.slug}/suggestions/")


async def partial_context_issue(ctx: Ctx) -> str:
    return await _rest(ctx, f"/partials/projects/{ctx.key}/context/", ref=ctx.issue)


async def partial_context_page(ctx: Ctx) -> str:
    return await _rest(ctx, f"/partials/projects/{ctx.key}/context/", ref=ctx.page)


# -- Graph content inside other routes: search with ``expand=1``, the item pages' "Decisions" block ------------


def _search_term(ctx: Ctx) -> str:
    """A word only the root issue (``<P>``) or the page linked to the issue (``<P>B``) matches."""
    return "database" if ctx.key == ctx.sweep.p else "opal"


async def search_expand(ctx: Ctx) -> str:
    return await _rest(ctx, "/api/v1/search/", q=_search_term(ctx), project_key=ctx.key, mode="keyword", expand=1)


_DECISION_BLOCK = re.compile(r'<section[^>]*data-testid="item-decisions".*?</section>', re.DOTALL)


async def _item_page(ctx: Ctx, url: str) -> str:
    """The item page's "Decisions" block (the graph content of the page), after the status and its row count.

    Only the block: the rest of the page is the issue or page itself (not a graph read). With issue tracking off
    the issue page answers 404, so its block is empty.
    """
    body = await _rest(ctx, url)
    block = _DECISION_BLOCK.search(body)
    rows = block.group(0).count('data-testid="item-decision"') if block else 0
    status = body.partition(" ")[0]
    return f"{status} decisions={rows} {block.group(0) if block else ''}"


async def page_issue_decisions(ctx: Ctx) -> str:
    return await _item_page(ctx, f"/issue/{ctx.issue}/")


async def page_wiki_decisions(ctx: Ctx) -> str:
    return await _item_page(ctx, f"/projects/{ctx.key}/wiki/{ctx.slug}/")


# -- MCP tools ---------------------------------------------------------------------------------------------------


async def mcp_get_links(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_get_links, ref=ctx.issue, depth=2)


async def mcp_get_links_window(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_get_links, ref=ctx.issue, depth=2, since="2000-01-01")


async def mcp_get_links_as_of(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_get_links, ref=ctx.issue, depth=2, as_of="2100-01-01")


async def mcp_get_links_path(ctx: Ctx) -> str:
    """The shortest path to the public follow-up, which only the private issue connects to the root."""
    target = ctx.sweep.refs["follow_up"] if ctx.key == ctx.sweep.p else ctx.page
    return await _tool(ctx, specivo_get_links, ref=ctx.issue, to=target)


async def mcp_context_pack(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_context_pack, ref=ctx.issue)


async def mcp_who_knows(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_who_knows, project_key=ctx.key, ref=ctx.issue)


async def mcp_who_knows_topic(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_who_knows, project_key=ctx.key, query="ledger")


async def mcp_decisions_list(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_decisions, project_key=ctx.key, op="list")


async def mcp_decisions_get(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_decisions, project_key=ctx.key, op="get", number=2 if ctx.key == ctx.sweep.p else 1)


async def mcp_glossary_list(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_glossary, project_key=ctx.key, op="list")


async def mcp_glossary_get(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_glossary, project_key=ctx.key, op="get", concept="Ledger")


async def mcp_knowledge_report(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_knowledge_report, project_key=ctx.key)


async def mcp_search_expand(ctx: Ctx) -> str:
    return await _tool(ctx, specivo_search, query=_search_term(ctx), project_key=ctx.key, mode="keyword", expand=1)


#: Every read: the name the sweep reports, the function, and what it covers (for the registry check).
READS: dict[str, Read] = {
    fn.__name__: fn
    for fn in [
        links_issue,
        links_wiki_page,
        links_any_node,
        links_person_hub,
        links_project,
        links_since,
        links_as_of,
        links_project_window,
        who_knows_ref,
        who_knows_topic,
        context_pack_issue,
        context_pack_page,
        context_pack_as_of,
        glossary_list,
        glossary_concept,
        glossary_mentions,
        glossary_match_count,
        decisions_list,
        decisions_detail,
        knowledge_report,
        page_glossary_list,
        page_glossary_concept,
        page_glossary_mentions,
        page_glossary_match_count,
        page_decisions_list,
        page_decision,
        partial_issue_mentions,
        partial_wiki_backlinks,
        partial_issue_suggestions,
        partial_wiki_suggestions,
        partial_context_issue,
        partial_context_page,
        partial_link_targets,
        search_expand,
        page_issue_decisions,
        page_wiki_decisions,
        mcp_get_links,
        mcp_get_links_window,
        mcp_get_links_as_of,
        mcp_get_links_path,
        mcp_context_pack,
        mcp_who_knows,
        mcp_who_knows_topic,
        mcp_decisions_list,
        mcp_decisions_get,
        mcp_glossary_list,
        mcp_glossary_get,
        mcp_knowledge_report,
        mcp_search_expand,
    ]
}


@dataclass(frozen=True)
class Count:
    """A read that shows a number and no private string: the number the first reader and the second get.

    ``private`` is (first member, second member) in the project with a private issue; ``module`` is
    (issue tracking on, off) in the module project.
    """

    pattern: str
    private: tuple[int, int]
    module: tuple[int, int]

    def of(self, body: str) -> int:
        match = re.search(self.pattern, body)
        assert match, f"count not found with {self.pattern!r} in:\n{body[:800]}"
        return int(match.group(1))


#: Reads whose control is a count (the private strings are never in the body, only how many there are).
COUNTS: dict[str, Count] = {
    "glossary_list": Count(r'"mention_count":(\d+)', (2, 1), (2, 1)),
    "glossary_concept": Count(r'"mention_count":(\d+)', (2, 1), (2, 1)),
    "glossary_match_count": Count(r'"count":(\d+)', (2, 1), (2, 1)),
    "page_glossary_list": Count(r'data-testid="glossary-mention-count"\s+data-count="(\d+)"', (2, 1), (2, 1)),
    "page_glossary_match_count": Count(r'data-issues="(\d+)"', (2, 1), (1, 0)),
    "mcp_glossary_list": Count(r"(\d+) mentions", (2, 1), (2, 1)),
    # The issue's block: its own decision and the hidden project's one linked to it. The page's block: the
    # hidden project's decision only. Module side: with issue tracking off the issue page itself is gone (404
    # for everyone, administrators included), so its block is too; the page's block keeps ``<P>B``'s decision,
    # which is sourced from the issue but is no issue: switching issue tracking off hides no decision, only the
    # issue key in it.
    "page_issue_decisions": Count(r"^\d+ decisions=(\d+)", (2, 1), (1, 0)),
    "page_wiki_decisions": Count(r"^\d+ decisions=(\d+)", (1, 0), (1, 1)),
}

#: Reads that answer a fixed status once issue tracking is off in the module project: the issue page is gone.
MODULE_OFF_STATUS: dict[str, str] = {"page_issue_decisions": "404"}

#: Reads with no control, each with the reason (they cannot show a private string or a count by design).
NO_CONTROL: dict[str, str] = {
    "mcp_decisions_list": "lists decision titles and numbers, which are readable by design; the sources are in the detail reads",  # noqa: E501
    "partial_issue_suggestions": "suggestions need an embedding model: empty at level 0 (the level 1 smoke test covers them)",  # noqa: E501
    "partial_wiki_suggestions": "suggestions need an embedding model: empty at level 0 (the level 1 smoke test covers them)",  # noqa: E501
}

#: The REST routes, web routes and MCP tools the reads above cover: route path -> read names.
ROUTES_COVERED: dict[str, tuple[str, ...]] = {
    "/api/v1/issues/{issue_ref}/links/": ("links_issue", "links_since", "links_as_of"),
    "/api/v1/projects/{project_key}/wiki/{slug}/links/": ("links_wiki_page",),
    "/api/v1/links/": ("links_any_node", "links_person_hub"),
    "/api/v1/projects/{project_key}/links/": ("links_project", "links_project_window"),
    "/api/v1/projects/{project_key}/who-knows/": ("who_knows_ref", "who_knows_topic"),
    "/api/v1/context-pack/": ("context_pack_issue", "context_pack_page", "context_pack_as_of"),
    "/api/v1/projects/{project_key}/glossary/": ("glossary_list",),
    "/api/v1/projects/{project_key}/glossary/match-count/": ("glossary_match_count",),
    "/api/v1/projects/{project_key}/glossary/{concept_id}/": ("glossary_concept",),
    "/api/v1/projects/{project_key}/glossary/{concept_id}/mentions/": ("glossary_mentions",),
    "/api/v1/projects/{project_key}/decisions/": ("decisions_list",),
    "/api/v1/projects/{project_key}/decisions/{number}/": ("decisions_detail",),
    "/api/v1/projects/{project_key}/knowledge-report/": ("knowledge_report",),
    "/projects/{project_key}/glossary/": ("page_glossary_list",),
    "/projects/{project_key}/glossary/match-count/": ("page_glossary_match_count",),
    "/projects/{project_key}/glossary/{concept_id}/": ("page_glossary_concept",),
    "/projects/{project_key}/glossary/{concept_id}/mentions/": ("page_glossary_mentions",),
    "/projects/{project_key}/decisions/": ("page_decisions_list",),
    "/projects/{project_key}/decisions/{number}/": ("page_decision",),
    "/partials/issues/{issue_ref}/mentions/": ("partial_issue_mentions",),
    "/partials/projects/{project_key}/wiki/{slug}/backlinks/": ("partial_wiki_backlinks",),
    "/partials/issues/{issue_ref}/suggestions/": ("partial_issue_suggestions",),
    "/partials/projects/{project_key}/wiki/{slug}/suggestions/": ("partial_wiki_suggestions",),
    "/partials/projects/{project_key}/context/": ("partial_context_issue", "partial_context_page"),
    "/partials/links/targets/": ("partial_link_targets",),
}

#: Routes outside the graph modules that embed graph content: route path -> read names.
EMBEDDED_ROUTES: dict[str, tuple[str, ...]] = {
    "/api/v1/search/": ("search_expand",),
    "/issue/{issue_ref}/": ("page_issue_decisions",),
    "/projects/{project_key}/wiki/{slug}/": ("page_wiki_decisions",),
}

#: Graph GET routes with no sweep entry, each with the reason.
ROUTES_EXEMPT: dict[str, str] = {
    "/projects/{project_key}/glossary/new/": "an empty form: it reads no project content",
    "/partials/projects/{project_key}/knowledge-navigation/": "two sidebar links, shown by the read rule of the Glossary, Graph and Decisions pages; no graph content",  # noqa: E501
    "/projects/{project_key}/decisions/new/": "an empty form: it reads no project content",
    "/api/v1/projects/{project_key}/decisions/link-targets/": (
        "picker suggestions: issues by the issue picker's visibility and this project's wiki pages by its read rule;"
        " no link or decision content (test_decision_pages_followups)"
    ),
    "/projects/{project_key}/decisions/{number}/edit/": "the edit form of a decision: the decision page's read, behind manage_decisions",  # noqa: E501
    "/projects/{project_key}/glossary/{concept_id}/merge/confirm/": "a confirmation step of a write, behind manage_glossary",  # noqa: E501
    "/api/v1/projects/{key}/concept-extraction/": "a project setting, not graph content",
    "/api/v1/projects/{project_key}/links/rebuild/status/": "an administrator's job status: counts only, behind manage_project",  # noqa: E501
    "/api/v1/projects/{project_key}/links/stats/": "an administrator's counts, behind manage_project",
    "/api/v1/admin/links/rebuild/status/": "administrators only",
    "/api/v1/projects/{project_key}/meetings/{number}/passage-links/": "meetings: the meetings leak suite",
    "/api/v1/issues/{issue_ref}/meeting-quotes/": "meetings: the meetings leak suite",
    "/api/v1/projects/{project_key}/wiki/{slug}/meeting-quotes/": "meetings: the meetings leak suite",
    "/api/v1/issues/{issue_ref}/conversation-quotes/": "meetings and chats: the leak suite, test_conversation_quotes",
    "/api/v1/projects/{project_key}/wiki/{slug}/conversation-quotes/": "meetings and chats: the leak suite",
}

#: The MCP tools that read the graph, by the read that covers them.
TOOLS_COVERED: dict[str, tuple[str, ...]] = {
    "specivo_get_links": ("mcp_get_links", "mcp_get_links_window", "mcp_get_links_as_of", "mcp_get_links_path"),
    "specivo_context_pack": ("mcp_context_pack",),
    "specivo_who_knows": ("mcp_who_knows", "mcp_who_knows_topic"),
    "specivo_decisions": ("mcp_decisions_list", "mcp_decisions_get"),
    "specivo_glossary": ("mcp_glossary_list", "mcp_glossary_get"),
    "specivo_knowledge_report": ("mcp_knowledge_report",),
    "specivo_search": ("mcp_search_expand",),
}

#: Graph tools with no sweep entry, each with the reason.
TOOLS_EXEMPT: dict[str, str] = {
    "specivo_link": "a write: its checks are in test_mcp_links and the link tests",
    "specivo_link_suggestion": "accept or dismiss of a suggestion (a write); suggestions need an embedding model",
    "specivo_dismiss_finding": "a write: its checks are in test_mcp_knowledge_health",
}

__all__ = [
    "COUNTS",
    "EMBEDDED_ROUTES",
    "NO_CONTROL",
    "READS",
    "ROUTES_COVERED",
    "ROUTES_EXEMPT",
    "TOOLS_COVERED",
    "TOOLS_EXEMPT",
    "Count",
    "Ctx",
]
