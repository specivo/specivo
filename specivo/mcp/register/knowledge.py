"""The ``knowledge`` toolset: questions over the link graph."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.who_knows import _who_knows
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_who_knows"],
    summary=(
        "Who knows about an issue, wiki page or topic: people ranked by their edges (assignee, author, editor, "
        "commenter, time) to it and its neighbours, with evidence refs."
    ),
    params={
        "project_key": "",
        "ref": "ACME-12 or wiki:ACME/slug.",
        "query": "A topic instead of ref.",
        "limit": "",
        "include_assignee": "",
    },
)
async def specivo_who_knows(
    project_key: Annotated[str, Field(description="Project key, e.g. ACME.")],
    ref: Annotated[
        str | None, Field(description="An issue (ACME-12) or wiki page (wiki:ACME/<slug>) of the project.")
    ] = None,
    query: Annotated[
        str | None, Field(description="A topic, searched in the project; give it instead of ref.", max_length=500)
    ] = None,
    limit: Annotated[int, Field(description="People at most (1-20).", ge=1, le=20)] = 5,
    include_assignee: Annotated[
        bool, Field(description="Count assignees (weight 3) as well as the project's people edges.")
    ] = True,
) -> str:
    """Who knows about an issue, a wiki page or a topic, best first.

    Looks at ``ref`` and its neighbours over links, relations and parent/child,
    or at the project's top search hits for ``query``, and ranks people by
    their edges to those items: assignee 3, author 2, wiki editor 2,
    commenter 1, time logger 1. People edges count only when the project
    switched them on (setting ``graph_people_edges``); the assignee always
    does unless ``include_assignee`` is false, and with no people edges that
    is an error (``people_edges_off``). Only what you may see counts.

    Returns JSON ``people``: ``user`` (``user:<login>``, readable with
    ``specivo_get_links``), ``login``, ``name``, ``active``, ``score`` and
    ``evidence`` (``ref`` and ``kinds`` per item), plus the ``kinds`` that
    counted and how many ``items`` were looked at.
    """
    async with _get_session_and_user() as (session, user):
        return await _who_knows(session, user, project_key, ref, query, limit, include_assignee)
