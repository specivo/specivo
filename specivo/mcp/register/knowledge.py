"""The ``knowledge`` toolset: questions over the link graph, and the decision log."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.audit_hold import held_audit
from specivo.mcp.tools.decisions import LIST_LIMIT_MAX, DecisionCall, _decisions_tool
from specivo.mcp.tools.who_knows import _who_knows
from specivo.mcp.untrusted import UserText
from specivo.models.user import User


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


@asynccontextmanager
async def _call() -> AsyncIterator[tuple[AsyncSession, User]]:
    async with held_audit(), _get_session_and_user() as (session, user):
        yield session, user


DecisionOp = Literal["list", "get", "create", "update", "supersede", "link", "unlink"]


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_decisions"],
    summary=(
        "A project's decision log (decision:ACME/12). op: list, get, create, update, supersede (number is "
        "superseded by `by`), link / unlink (implemented_by an issue, documented_in a page, relates)."
    ),
    params={
        "project_key": "",
        "op": "",
        "number": "The decision's number.",
        "title": "",
        "statement": "",
        "rationale": "",
        "status": "",
        "decided_on": "YYYY-MM-DD.",
        "needs_implementation": "",
        "deciders": "user:<login> or a name.",
        "source": "ACME-12, ACME-12#3, wiki:ACME/slug.",
        "lock_version": "",
        "by": "",
        "link_type": "",
        "target_ref": "",
        "link_id": "",
        "since": "",
        "until": "",
        "decider": "",
        "q": "",
        "item_ref": "",
        "limit": "",
        "offset": "",
    },
)
async def specivo_decisions(  # noqa: PLR0913
    project_key: Annotated[str, Field(description="Project key, e.g. ACME.")],
    op: Annotated[DecisionOp, Field(description="What to do; see the tool's help.")],
    number: Annotated[
        int | None, Field(description="The decision's number (decision:ACME/<number>); all ops but list and create.")
    ] = None,
    title: Annotated[str | None, Field(description="One line, up to 255 characters.", max_length=255)] = None,
    statement: Annotated[str | None, Field(description="What was decided (Markdown).", max_length=100_000)] = None,
    rationale: Annotated[
        str | None, Field(description="Why (Markdown); on update an empty string clears it.", max_length=100_000)
    ] = None,
    status: Annotated[
        str | None,
        Field(
            description=(
                "create/update: proposed, accepted (default) or rejected; superseded comes only from op=supersede. "
                "list: a status, or current (proposed and accepted)."
            )
        ),
    ] = None,
    decided_on: Annotated[
        str | None, Field(description="The day it was decided, YYYY-MM-DD; on update an empty string clears it.")
    ] = None,
    needs_implementation: Annotated[
        bool | None, Field(description="Whether work is still needed to carry it out (default true).")
    ] = None,
    deciders: Annotated[
        list[str] | None,
        Field(
            description=(
                "Who decided: user:<login> for a user you may see, anything else is a name of someone without an "
                "account. On update the list replaces the deciders."
            ),
            max_length=50,
        ),
    ] = None,
    source: Annotated[
        str | None,
        Field(
            description=(
                "Where it was decided: an issue (ACME-12), a comment (ACME-12#3, wiki:ACME/slug#2) or a page "
                "(wiki:ACME/slug). On update an empty string clears it."
            ),
            max_length=512,
        ),
    ] = None,
    lock_version: Annotated[
        int | None,
        Field(description="update (required) and supersede (optional): the decision's lock_version as you read it."),
    ] = None,
    by: Annotated[
        int | None, Field(description="supersede: the number of the decision that replaces this one (same project).")
    ] = None,
    link_type: Annotated[
        Literal["implemented_by", "documented_in", "relates"] | None,
        Field(description="link: implemented_by an issue, documented_in a wiki page, relates either."),
    ] = None,
    target_ref: Annotated[
        str | None, Field(description="link/unlink: an issue (ACME-20) or a page (wiki:ACME/slug).", max_length=512)
    ] = None,
    link_id: Annotated[
        int | None, Field(description="unlink: the link's id (#id in op=get), instead of target_ref.")
    ] = None,
    since: Annotated[
        str | None, Field(description="list: decided (or recorded, when no day was given) on or after; YYYY-MM-DD, 7d.")
    ] = None,
    until: Annotated[str | None, Field(description="list: decided (or recorded) before; YYYY-MM-DD or 7d.")] = None,
    decider: Annotated[str | None, Field(description="list: a decider's login or name.", max_length=255)] = None,
    q: Annotated[
        str | None, Field(description="list: text in the title, statement or rationale.", max_length=500)
    ] = None,
    item_ref: Annotated[
        str | None,
        Field(description="list: an issue or page; the decisions taken there or linked to it.", max_length=512),
    ] = None,
    limit: Annotated[int, Field(description="list: decisions at most.", ge=1, le=LIST_LIMIT_MAX)] = 25,
    offset: Annotated[int, Field(description="list: decisions to skip.", ge=0)] = 0,
) -> str:
    """Read and keep a project's decision log.

    Decisions are numbered per project (``decision:ACME/12``; a number is never
    reused). Reading needs view access to the project's issues or wiki; the
    writing ops need the ``manage_decisions`` permission (and, for an agent
    acting for a person, the person's too). A source or link target you may
    not open is refused like a missing one.

    - ``list``: newest first, one line each. Filters ``status``, ``since`` /
      ``until``, ``decider``, ``q``, ``item_ref``.
    - ``get``: one decision: status, deciders, source, supersedes /
      superseded by, who recorded it (and for whom), links with their ids,
      statement and rationale.
    - ``create``: ``title`` and ``statement`` required.
    - ``update``: the fields given change; ``lock_version`` required (a stale
      one is a conflict: read again).
    - ``supersede``: decision ``number`` is superseded by decision ``by``; a
      cycle is refused (``supersede_cycle``).
    - ``link`` / ``unlink``: ``link_type`` and ``target_ref``; unlink by
      ``link_id`` or ``target_ref``.
    """
    call = DecisionCall(
        number=number,
        title=title,
        statement=statement,
        rationale=rationale,
        status=status,
        decided_on=decided_on,
        needs_implementation=needs_implementation,
        deciders=deciders,
        source=source,
        lock_version=lock_version,
        by=by,
        link_type=link_type,
        target_ref=target_ref,
        link_id=link_id,
        since=since,
        until=until,
        decider=decider,
        q=q,
        item_ref=item_ref,
        limit=limit,
        offset=offset,
    )
    async with _call() as (session, user):
        return await _decisions_tool(session, user, project_key, op, call)
