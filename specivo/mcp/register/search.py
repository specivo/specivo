"""Search across issues, wiki pages, meetings and chats."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.search import _search
from specivo.mcp.untrusted import UserText
from specivo.services.search_passages import parse_filters
from specivo.services.search_projects import MAX_SEARCH_PROJECT_KEY_LENGTH, MAX_SEARCH_PROJECTS

_ProjectKey = Annotated[str, Field(max_length=MAX_SEARCH_PROJECT_KEY_LENGTH)]


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_search"],
    summary="Search issues, comments, wiki, files, decisions, meetings and chats. ACME-42 finds that issue first.",
    params={
        "project_key": "",
        "project_keys": "",
        "mode": "hybrid (default), keyword (exact) or semantic.",
        "expand": "1 adds links to the top 5 hits.",
        "scope": "",
        "kind": "",
        "speaker": "Login, name or 'me'.",
        "client": "",
        "conversation": "chat:ACME/7 or meeting:ACME/12.",
        "date_from": "ISO date (UTC); default: 12 months ago.",
        "date_to": "ISO date (UTC).",
    },
)
async def specivo_search(  # noqa: PLR0913 - one parameter per tool argument
    query: Annotated[str, Field(description="Search query.")],
    project_key: Annotated[str | None, Field(description="Limit to this project. Uppercase, e.g. ACME.")] = None,
    scope: Annotated[
        Literal["all", "issues", "wiki", "comments", "attachments", "decisions", "conversations", "meetings", "chats"],
        Field(
            description="'all' or one type: 'issues', 'wiki', 'comments', 'attachments', 'decisions', "
            "'conversations' (what was said in meetings and chats), 'meetings' or 'chats'."
        ),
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
    kind: Annotated[
        Literal["meeting", "chat"] | None, Field(description="Only what was said in meetings, or in chats.")
    ] = None,
    speaker: Annotated[
        str | None,
        Field(description="Who said it: a login, a name in the conversation, or 'me' (you, or your person)."),
    ] = None,
    client: Annotated[str | None, Field(description="Only this client's chats and meetings, by its key.")] = None,
    conversation: Annotated[
        str | None, Field(description="Only this conversation: 'chat:ACME/7' or 'meeting:ACME/12'.")
    ] = None,
    date_from: Annotated[
        str | None,
        Field(description="Said from this ISO date or date-time on; UTC unless it has an offset."),
    ] = None,
    date_to: Annotated[
        str | None,
        Field(description="Said up to this ISO date (that day included) or date-time; UTC unless it has an offset."),
    ] = None,
) -> str:
    """Search across issues, comments, wiki pages, attachments, decisions, meetings and chats.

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
    What was said in a meeting or written in a chat comes as its ref, time (UTC)
    and speaker, the conversation's title, then the words: ``chat:ACME/7#p1532
    [2026-12-03 10:41 Dana Wong] Launch``. kind, speaker, client, conversation,
    date_from and date_to narrow these and leave the other types out. Without a
    date only the last 12 months of meetings and chats are searched.
    Use project_key for one project or project_keys for a list of project keys.
    When supplied, project_keys takes precedence; an empty list searches all
    readable projects. A project you cannot reach is refused like a missing key.
    To see what a hit is connected to (links, backlinks, relations, parent
    and children), pass expand=1: the top 5 issue and wiki page hits each get
    up to 10 neighbours from the link graph, as ``SRC -kind-> DST "title"``
    lines, only what you may see. Follow it further with specivo_get_links.
    """
    async with _get_session_and_user() as (session, user):
        passages = parse_filters(
            kind=kind,
            speaker=speaker,
            client=client,
            conversation=conversation,
            date_from=date_from,
            date_to=date_to,
        )
        return await _search(
            session,
            user,
            query,
            project_key,
            scope,
            limit,
            mode,
            expand,
            project_keys=project_keys,
            passages=passages,
        )
