"""Search across issues and wiki pages."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.search import _search
from specivo.mcp.untrusted import UserText
from specivo.services.search_projects import MAX_SEARCH_PROJECT_KEY_LENGTH, MAX_SEARCH_PROJECTS

_ProjectKey = Annotated[str, Field(max_length=MAX_SEARCH_PROJECT_KEY_LENGTH)]


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_search"],
    summary="Search issues, comments, wiki, attachments and decisions. ACME-42 finds that issue first.",
    params={
        "project_key": "Limit to this project, e.g. ACME.",
        "project_keys": "",
        "mode": "'hybrid' (default), 'keyword' (exact), 'semantic' (conceptual).",
        "expand": "1 adds links to the top 5 hits.",
        "scope": "",
    },
)
async def specivo_search(
    query: Annotated[str, Field(description="Search query.")],
    project_key: Annotated[str | None, Field(description="Limit to this project. Uppercase, e.g. ACME.")] = None,
    scope: Annotated[
        Literal["all", "issues", "wiki", "comments", "attachments", "decisions"],
        Field(description="'all' or one type: 'issues', 'wiki', 'comments', 'attachments', 'decisions'."),
    ] = "all",
    limit: Annotated[int, Field(description="Max results to return (1-50).", ge=1, le=50)] = 10,
    mode: Annotated[
        Literal["hybrid", "keyword", "semantic"],
        Field(
            description=(
                "Search mode: 'hybrid' (default, FTS + semantic with RRF fusion), "
                "'keyword' (tsvector FTS only — fast, exact-match), "
                "'semantic' (pgvector embeddings — conceptual matches). "
                "Use 'hybrid' unless you need a specific behavior."
            )
        ),
    ] = "hybrid",
    expand: Annotated[
        int,
        Field(
            description=(
                "1 to list, under each of the top 5 issue and wiki page hits, what it is linked to in the link "
                "graph (links, backlinks, relations, parent, children, tags, version, assignee), one line per "
                "link. 0 (default) for hits only."
            ),
            ge=0,
            le=1,
        ),
    ] = 0,
    project_keys: Annotated[
        list[_ProjectKey] | None,
        Field(
            description="Project keys to search, e.g. ['ACME', 'OPS']. Overrides project_key.",
            max_length=MAX_SEARCH_PROJECTS,
        ),
    ] = None,
) -> str:
    """Search across issues, comments, wiki pages, attachments and decisions.

    Defaults to hybrid search, which fuses full-text (tsvector) and semantic
    (pgvector) results via reciprocal-rank fusion — best general-purpose recall.
    Use mode='keyword' for exact-text queries or mode='semantic' for conceptual
    lookups. Issue references such as ACME-42 work in every mode: the issue
    itself is listed first (also under a reference it had before a move), and
    issues, comments and wiki pages mentioning it follow. An imported issue is
    found by its source number too (``RT #123``, ``#123``, or a key such as
    ``PROJ-7``).

    Returns results with type, title, subtitle, and snippet, after the number
    of matches (keyword search stops counting at 1000 and says ``1000+``); a decision hit is
    ``decision:KEY/N``, its title and its status. scope='decisions' finds
    decisions only.
    Use project_key for one project or project_keys for a list of project keys.
    When supplied, project_keys takes precedence; an empty list searches all
    readable projects. A project you cannot reach is refused like a missing key.
    To see what a hit is connected to (links, backlinks, relations, parent
    and children), pass expand=1: the top 5 issue and wiki page hits each get
    up to 10 neighbours from the link graph, as ``SRC -kind-> DST "title"``
    lines, only what you may see. Follow it further with specivo_get_links.
    """
    async with _get_session_and_user() as (session, user):
        return await _search(session, user, query, project_key, scope, limit, mode, expand, project_keys=project_keys)
