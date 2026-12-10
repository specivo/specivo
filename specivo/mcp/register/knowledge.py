"""The ``knowledge`` toolset: questions over the link graph, the decision log, the glossary and knowledge health."""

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
from specivo.mcp.tools.glossary import LIST_LIMIT_MAX as GLOSSARY_LIMIT_MAX
from specivo.mcp.tools.glossary import GlossaryCall, _glossary_tool
from specivo.mcp.tools.knowledge_health import LIMIT_MAX as KNOWLEDGE_LIMIT_MAX
from specivo.mcp.tools.knowledge_health import dismiss_finding, knowledge_report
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
                "account. On update the list replaces the deciders you can see; hidden ones stay."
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


GlossaryOp = Literal["list", "get", "create", "update", "archive", "restore", "promote", "merge"]
ConceptKindArg = Literal["feature", "external_system", "decision", "term"]


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_glossary"],
    summary=(
        "A project's glossary: curated concepts with aliases, and concepts the model extracted. op: list, get, "
        "create, update, archive, restore, promote (extracted to curated), merge (concept into `into`)."
    ),
    params={
        "project_key": "",
        "op": "",
        "concept": "Id or a name or alias.",
        "name": "",
        "kind": "",
        "description": "",
        "match_case": "",
        "aliases": "",
        "add_aliases": "",
        "remove_aliases": "",
        "match_case_aliases": "",
        "into": "",
        "q": "",
        "curated": "",
        "archived": "",
        "limit": "",
        "offset": "",
    },
)
async def specivo_glossary(  # noqa: PLR0913 - one parameter per tool argument
    project_key: Annotated[str, Field(description="Project key, e.g. ACME.")],
    op: Annotated[GlossaryOp, Field(description="What to do; see the tool's help.")],
    concept: Annotated[
        str | None,
        Field(
            description="The concept: its id (12) or any of its terms (a name or alias); all ops but list and create."
        ),
    ] = None,
    name: Annotated[
        str | None, Field(description="create (required) / update: the concept's name, 2-200 characters.")
    ] = None,
    kind: Annotated[
        ConceptKindArg | None,
        Field(description="create / update: feature, external_system, decision or term (default)."),
    ] = None,
    description: Annotated[
        str | None,
        Field(
            description="create / update: what it means (Markdown); on update an empty string clears it.",
            max_length=10_000,
        ),
    ] = None,
    match_case: Annotated[
        bool | None, Field(description="create / update: the name matches only as written (short acronyms).")
    ] = None,
    aliases: Annotated[
        list[str] | None,
        Field(
            description="create: the aliases; update: replaces every alias (an empty list removes them).",
            max_length=200,
        ),
    ] = None,
    add_aliases: Annotated[list[str] | None, Field(description="update: aliases to add.", max_length=200)] = None,
    remove_aliases: Annotated[list[str] | None, Field(description="update: aliases to remove.", max_length=200)] = None,
    match_case_aliases: Annotated[
        list[str] | None,
        Field(description="Those of aliases / add_aliases that match only as written (such as CI).", max_length=200),
    ] = None,
    into: Annotated[
        str | None, Field(description="merge: the curated concept that remains (id, name or alias).")
    ] = None,
    q: Annotated[str | None, Field(description="list: text in a name or alias.", max_length=200)] = None,
    curated: Annotated[
        bool | None, Field(description="list: true for glossary concepts, false for extracted ones.")
    ] = None,
    archived: Annotated[bool, Field(description="list: only archived concepts.")] = False,
    limit: Annotated[int, Field(description="list: concepts at most.", ge=1, le=GLOSSARY_LIMIT_MAX)] = 25,
    offset: Annotated[int, Field(description="list: concepts to skip.", ge=0)] = 0,
) -> str:
    """Read and keep a project's glossary.

    A concept has a name and aliases ("Single sign-on": "SSO", "OIDC login");
    a term belongs to one curated concept of the project (a clash is
    ``glossary_term_taken``; an extracted concept holding it is taken over). Limits: 2 to 200 characters a
    term, 50 terms a concept, 2,000 active terms a project
    (``glossary_limit``). Curated concepts stay when concept extraction is off;
    extracted ones (``curated: false``) are listed only to readers who may
    see where they were found, and can be promoted or merged into a curated
    one. Reading needs view access to the project's issues or wiki; the
    writing ops need the ``manage_glossary`` permission (and, for an agent
    acting for a person, the person's too).

    - ``list``: by name, one line each (id, name, kind, curated or extracted,
      mentions you may see, aliases). Filters ``q``, ``kind``, ``curated``,
      ``archived``.
    - ``get``: one concept: ref (``concept:ACME/<name>``, readable with
      ``specivo_get_links``), aliases, who curated it and for whom, the first
      mentions you may see, the description.
    - ``create``: ``name`` required; ``kind``, ``description``,
      ``aliases``, ``match_case``, ``match_case_aliases``.
    - ``update`` (curated concepts): the fields given change; ``aliases``
      replaces them, or ``add_aliases`` / ``remove_aliases``.
    - ``archive`` / ``restore``: hide a concept (its terms stay taken) or
      bring it back.
    - ``promote``: an extracted concept becomes curated.
    - ``merge``: ``concept`` goes into the curated ``into``: its terms become
      aliases, its mentions move, and it is gone.
    """
    call = GlossaryCall(
        concept=concept,
        name=name,
        kind=kind,
        description=description,
        match_case=match_case,
        aliases=aliases,
        add_aliases=add_aliases,
        remove_aliases=remove_aliases,
        match_case_aliases=match_case_aliases,
        into=into,
        q=q,
        curated=curated,
        archived=archived,
        limit=limit,
        offset=offset,
    )
    async with _call() as (session, user):
        return await _glossary_tool(session, user, project_key, op, call)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_knowledge_report"],
    summary=(
        "Knowledge health findings by rule: stale_page, resolved_without_docs, decision_without_issue, "
        "orphan_page, broken_link."
    ),
    params={"project_key": "", "rules": "", "limit": "", "offset": ""},
)
async def specivo_knowledge_report(
    project_key: Annotated[str, Field(description="Project key, e.g. ACME.")],
    rules: Annotated[
        list[str] | None,
        Field(description="Rules to run; all of them when omitted.", max_length=20),
    ] = None,
    limit: Annotated[int, Field(description="Findings at most.", ge=1, le=KNOWLEDGE_LIMIT_MAX)] = 25,
    offset: Annotated[int, Field(description="Findings to skip.", ge=0)] = 0,
) -> str:
    """Where a project's knowledge is stale or missing, found by fixed rules (no model involved).

    - ``stale_page``: a page that documents or implements an issue (typed
      link) that was closed, resolved, reopened or had its subject or
      description changed after the page's last edit (plus a grace period).
    - ``resolved_without_docs``: a finished issue of the configured trackers
      (Feature by default) that no page links to or mentions.
    - ``decision_without_issue``: an accepted decision that needs
      implementation and has no ``implemented_by`` issue.
    - ``orphan_page``: a top-level page (not the home page) nothing links to.
    - ``broken_link``: an issue or page whose text links to something that
      does not exist.

    Only what you may see is listed or counted. Dismissed findings are left
    out until their facts change (``specivo_dismiss_finding``). The rules'
    parameters are the project setting ``knowledge_health``.
    """
    async with _get_session_and_user() as (session, user):
        return await knowledge_report(session, user, project_key, rules, limit, offset)


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_dismiss_finding"],
    summary="Dismiss a knowledge health finding until its facts change.",
    params={"project_key": "", "rule": "", "subject_ref": "ACME-12, wiki:ACME/slug, decision:ACME/3.", "reason": ""},
)
async def specivo_dismiss_finding(
    project_key: Annotated[str, Field(description="Project key, e.g. ACME.")],
    rule: Annotated[str, Field(description="The finding's rule, e.g. stale_page.", max_length=40)],
    subject_ref: Annotated[
        str, Field(description="The finding's subject: ACME-12, wiki:ACME/<slug> or decision:ACME/<n>.", max_length=512)
    ],
    reason: Annotated[str | None, Field(description="Why it needs no action (shown with it).", max_length=255)] = None,
) -> str:
    """Hide a current finding of ``specivo_knowledge_report`` until its facts change.

    A stale page dismissed now comes back when the issue changes again; a
    broken link finding when the set of broken links changes. Needs
    ``edit_issues`` for an issue finding, ``manage_wiki`` for a page finding,
    ``manage_decisions`` for a decision finding. A finding you may not see, or
    that does not exist (any more), is not found.
    """
    async with _call() as (session, user):
        return await dismiss_finding(session, user, project_key, rule, subject_ref, reason)
