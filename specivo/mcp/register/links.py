"""The link graph and link suggestions."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from specivo.core.constants import (
    CONTEXT_PACK_DEFAULT_BUDGET,
    CONTEXT_PACK_MAX_BUDGET,
    CONTEXT_PACK_MIN_BUDGET,
    RESOLVE_REFS_MAX,
)
from specivo.core.time_window import AS_OF, SINCE, UNTIL, WINDOW_DOCS
from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.context_pack import _context_pack
from specivo.mcp.tools.links import _get_links, _link, _link_suggestion, _resolve_refs
from specivo.mcp.untrusted import UserText
from specivo.services.entity_link_refs import MAX_REF_CHARS


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_get_links"],
    summary=(
        "Read links around an issue, page, decision, meeting, chat or hub. Filter by edge or time; to= finds a path."
    ),
    params={
        "ref": "ACME-12, wiki:ACME/slug, decision:ACME/3, tag:ACME/x, version:ACME/1.2, user:login.",
        "direction": "'in' (what points here), 'out' (what it links to) or 'both'.",
        "depth": "1, or 2 to expand neighbours (3 from a hub).",
        "types": "Edge kinds to keep, e.g. ['relation', 'wiki_link', 'tagged'].",
        "limit": "",
        "to": "Another ref: return the shortest path to it instead.",
        "filter": 'Keep issues matching every key, e.g. {"status": "open"}; origin/confirmed keep edges.',
        "format": "'json' (default) or 'compact' (one line per edge).",
        "include_suggestions": "Also list suggested (similar) links.",
        "since": "Edges made from this ISO date/time on.",
        "until": "Edges made before this ISO date/time (a date: its end).",
        "as_of": "The graph as it was then; not with since/until/filter.",
    },
)
async def specivo_get_links(  # noqa: PLR0913 - one parameter per tool argument
    ref: Annotated[
        str,
        Field(
            description=(
                "An issue (ACME-12), a wiki page (wiki:ACME/<slug>), a decision (decision:ACME/<number>), a "
                "meeting (meeting:ACME/<number>), a chat (chat:ACME/<number>), or a structured node: tag:ACME/<name>, "
                "component:ACME/<value>, metadata:ACME/<key>/<value>, version:ACME/<name>, sprint:ACME/<name>, "
                "user:<login>, client:<key>, or an extracted concept: concept:ACME/<name>."
            )
        ),
    ],
    direction: Annotated[
        Literal["in", "out", "both"],
        Field(
            description=(
                "'in' = what points here: backlinks, relations towards it (and 'relates'), parent and "
                "children; for a tag, version, sprint, component or user, its members; 'out' = what it links "
                "to, all its relations, parent, children, attachments, commits, pull requests, tags, version, "
                "sprint, assignee and metadata values; 'both' (default)."
            )
        ),
    ] = "both",
    depth: Annotated[
        int,
        Field(
            description=(
                "1 (default), or 2 to also expand the linked issues and wiki pages once. From a tag, component, "
                "metadata, version, sprint or user ref, up to 3 (for example version -> issues -> tags -> pages "
                'with types=["tagged"]).'
            ),
            ge=1,
            le=3,
        ),
    ] = 1,
    types: Annotated[
        list[str] | None,
        Field(
            description=(
                "Edge kinds to keep; when omitted, all but attachment. Text links: wiki_link, mention, "
                "attachment_link. Structured: relation, parent, child, attachment, commit, pull_request. "
                "Decisions: decision_link (label implemented_by, documented_in or relates), decided_in, supersedes. "
                "Structured nodes: tagged, in_component, in_metadata, targets_version, in_sprint, assigned_to; "
                "people (only where the project switched them on, count in label): authored, commented, edited, "
                "logged_time, spoke_in, wrote_in. "
                "Meetings and chats: discussed_in, requested_in (a chat the issue was asked for in), with quote; "
                "clients: with_client, client_of. "
                "Naming a structured-node kind also expands those nodes at depth 2. typed_link: a link someone "
                "made by accepting a suggestion. similar: suggested links, only when named (or with "
                "include_suggestions). mentions (or concept): concepts extracted by the project's AI provider "
                "(features, external systems, decisions, terms), confidence in label, passage quoted."
            )
        ),
    ] = None,
    limit: Annotated[int, Field(description="Neighbour nodes at most (1-200).", ge=1, le=200)] = 50,
    to: Annotated[
        str | None,
        Field(
            description=(
                "Another ref: return the shortest path from ref to it instead of the neighbours (at most 4 "
                "hops, over links you may see). Steps through issues and wiki pages; through tags, versions "
                "and other structured nodes only when types names their kind."
            )
        ),
    ] = None,
    filter: Annotated[
        dict[str, str | bool | list[str]] | None,
        Field(
            description=(
                'Keep only the issues whose properties match every key, e.g. {"status": "open", '
                '"component": "importer"}. Keys: status (open, closed or a status name), tracker, '
                "version, assignee (a login or me), component or another metadata key in graph_metadata_keys. "
                "A list means any of them. The root is always kept; wiki pages are dropped. On the edges "
                'instead: origin (e.g. ["person", "text"]) and confirmed (true, "person", "agent_for_user", '
                "or false for what nobody confirmed yet)."
            )
        ),
    ] = None,
    format: Annotated[
        Literal["json", "compact"],
        Field(
            description=(
                "'json' (default) or 'compact': one line per edge, SRC -kind-> DST \"title\", after a header "
                "line with the root and whether the result was truncated."
            )
        ),
    ] = "json",
    include_suggestions: Annotated[
        bool,
        Field(
            description=(
                "Also return suggested links: edges of kind similar (suggested: true, score in label, "
                "method: embedding or keyword) "
                "to issues and wiki pages with similar content that nothing links yet, and concept mentions below "
                "the project's confidence threshold (kind mentions, suggested: true). Off by default."
            )
        ),
    ] = False,
    since: Annotated[
        str | None, Field(description="Keep the edges made at or after this time. " + WINDOW_DOCS[SINCE])
    ] = None,
    until: Annotated[
        str | None, Field(description="Keep the edges made before this time. " + WINDOW_DOCS[UNTIL])
    ] = None,
    as_of: Annotated[
        str | None,
        Field(
            description=(
                "The graph as it was at this time: no edge made later, no issue created later, no page whose first "
                "version is later, issue statuses as they were then (status_as_of), no suggested links. "
                "Decisions show today's status and source, and no supersedes edges (a supersession has no date). "
                + WINDOW_DOCS[AS_OF]
            )
        ),
    ] = None,
) -> str:
    """Navigate the link graph: backlinks and links of an issue or wiki page, or the members of a tag, version, etc.

    Combines links written in text -- ``[[Page]]`` and ``[[KEY:Page]]`` wiki links,
    ``wiki:KEY/slug`` mentions, issue keys such as ``ACME-42``, links to issues,
    wiki pages and attachments of this instance --
    in issue descriptions, comments and wiki pages, with relations, parent and
    children, commits and pull requests, and the structured nodes items share:
    tags (issues and pages), the version, the sprint, the assignee, metadata
    values such as ``component`` (the project's ``graph_metadata_keys``) and
    the SHAs in the ``commits`` metadata. Use it to find the wiki pages that
    document an issue, everything in a version or component, or everything
    that would be affected by a change.

    Concepts (``concept:ACME/<name>``) are features, external systems,
    decisions and terms that the project's own AI provider extracted from its
    issues and wiki pages, when the project switched that on; an issue or page
    points at each concept it mentions (kind ``mentions``, the model's
    confidence in ``label``, the quoted ``passage``). They are hints made by a
    model: read the passage before relying on one.

    Tags, versions, sprints, components, users and concepts are hubs: a hub you start
    from lists its members (``version:ACME/1.2`` gives the issues in 1.2; add
    depth=2 and types such as ["targets_version", "assigned_to", "tagged"] for
    their assignees and tags). Elsewhere a hub is a leaf with ``degree``, the
    number of items you may see that point at it; it is expanded only when its
    kind is named in ``types``.

    Returns JSON: ``root``, ``nodes`` (ref, type, title, status, url, project;
    ``degree`` on hubs; ``attachments`` = the number of files on each issue and
    wiki page, which are not listed as nodes unless ``types`` names
    ``attachment``), ``edges`` (source, target, kind, direction relative to
    the root, label, relation_type, ``via`` = the comment a link is written in,
    ``broken`` for a link to something that does not exist) and ``truncated``
    (true only when a neighbour or a second-hop expansion was left out). Each
    link is listed once, even at depth 2 where both its ends are read. Only
    what you may see is returned: a link to or from an item you cannot see is
    left out entirely, and degrees count only what you may see.
    ``specivo_show_issue`` and ``specivo_read_wiki`` already list the direct
    text links and relations inline; call this for depth 2, hubs, filters or JSON.

    ``to=<ref>`` answers "how is A connected to B": the shortest path, as
    JSON ``path`` (``hops``, ordered ``nodes`` and ``edges``), or ``path: null``
    with ``reason`` ``no_path_within_4_hops`` or ``budget_exhausted`` (the
    search stops after 500 nodes). It never passes through an item you cannot
    see. ``filter`` keeps the issues that match after the read (for example
    ``version:ACME/1.2`` with ``{"component": "importer"}``); tags, versions and
    other structured nodes stay while they are linked to a kept issue.
    ``format="compact"`` saves tokens: one line per edge, titles written once.

    Every stored edge has ``id`` (``link:12``, ``relation:7``, ``mention:31``)
    and ``provenance``: ``origin``, ``detail``, ``by``, ``agent``,
    ``on_behalf_of`` or ``autonomous``, ``confirmation`` (``explicit``,
    ``confirmed``, ``agent_confirmed``, ``unconfirmed``), ``confirmed_by``,
    ``confirmed_on_behalf_of``; null for an edge read live (parent, file,
    tag). The compact format marks a link nobody made on purpose
    (``{llm 0.72 unconfirmed}``) and an agent's (``{agent for alex}``).

    Every edge carries ``at``: when it came into being (a link: when it first
    appeared in its text; a relation, tag, file, commit or pull request: when
    it was added; a version, sprint, assignee or parent: the change that set
    the current value). ``since`` and ``until`` keep the edges made in that
    period, and the nodes they join, at every hop (so depth 2 goes on only
    from nodes reached inside it); ``as_of`` shows what existed at that time
    and still exists, and the answer says ``as_of_semantics:
    "created_before"``: a link removed since is not brought back. The root is
    always kept; an empty period returns the root alone. Dates without a time
    are in your time zone; the answer's ``window`` gives the exact bounds.
    ``to=`` follows only edges inside the window too.

    A user you may not see in the user list is ``a person`` in ``by``,
    ``on_behalf_of`` and ``confirmed_*``. Concepts people curate in the
    glossary (specivo_glossary, any alias names the concept) are shown to
    every reader of the project; an item whose text holds one of their terms
    mentions it by rule (``{rule:glossary}``, label ``1.00``).

    Suggested links (kind ``similar``) are left out unless ``types`` names
    ``similar`` or ``include_suggestions`` is true. They are not links: they
    pair items whose content is close (same project, same embedding model)
    and that nothing links yet. Accept or dismiss one with
    specivo_link_suggestion.
    """
    async with _get_session_and_user(replica_read=True) as (session, user):
        return await _get_links(
            session,
            user,
            ref,
            direction,
            depth,
            types,
            limit,
            to,
            filter,
            format,
            include_suggestions,
            since,
            until,
            as_of,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_link_suggestion"],
    summary=(
        "Accept or dismiss a suggested link (kind 'similar') between two issues or wiki pages. Accepting two issues "
        "makes a relation; otherwise a typed link. Needs edit rights on ref's project."
    ),
    params={
        "op": "",
        "ref": "From: ACME-12 or wiki:ACME/slug.",
        "other_ref": "To: an issue or wiki page ref.",
        "link_type": "accept: a relation type (issues) or documents/implements/see_also/... (pages).",
    },
)
async def specivo_link_suggestion(
    op: Annotated[
        Literal["accept", "dismiss"],
        Field(description="accept (make it a real link) or dismiss (never suggest it again)."),
    ],
    ref: Annotated[
        str,
        Field(
            description=(
                "The issue (ACME-12) or wiki page (wiki:ACME/<slug>) the link goes from; the permission is "
                "checked in its project."
            )
        ),
    ],
    other_ref: Annotated[str, Field(description="The other end of the suggested link, an issue or wiki page ref.")],
    link_type: Annotated[
        str | None,
        Field(
            description=(
                "With accept. Two issues: a relation type, read 'ref <type> other_ref' (relates, blocks, blocked, "
                "duplicates, duplicated, precedes, follows, copied_to, copied_from; default relates). An issue and "
                "a page, or two pages: documents, implements, decided_in, supersedes or see_also (default "
                "see_also)."
            )
        ),
    ] = None,
) -> str:
    """Accept or dismiss a suggested link (kind ``similar``) between two issues or wiki pages.

    Suggestions are listed as ``Possibly related`` by specivo_show_issue and
    specivo_read_wiki, and by specivo_get_links with include_suggestions=true.
    Accepting two issues creates a normal relation (needs
    manage_issue_relations); accepting an issue and a page, or two pages,
    stores a typed link from ``ref`` to ``other_ref`` (needs edit_issues on an
    issue, manage_wiki on a page) that the link graph lists as ``typed_link``.
    Dismissing needs the same permission and hides the pair for good.
    """
    async with _get_session_and_user() as (session, user):
        return await _link_suggestion(session, user, op, ref, other_ref, link_type)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_link"],
    summary="Add or remove a typed link between an issue and a page, or two pages; confirm or reject an edge.",
    params={
        "op": "",
        "ref": "From: ACME-12 or wiki:ACME/slug.",
        "other_ref": "To: an issue or page ref.",
        "link_type": "For add.",
        "edge": "e.g. link:12, mention:31.",
    },
)
async def specivo_link(
    op: Annotated[
        Literal["add", "remove", "confirm", "reject"],
        Field(
            description=(
                "add (a typed link from ref to other_ref), remove (by edge, or the link between ref and other_ref), "
                "confirm or reject (a rule's or model's edge, by edge)."
            )
        ),
    ],
    ref: Annotated[
        str | None,
        Field(
            description="The issue (ACME-12) or wiki page (wiki:ACME/<slug>) the link goes from.",
            max_length=MAX_REF_CHARS,
        ),
    ] = None,
    other_ref: Annotated[
        str | None,
        Field(description="The other end: an issue or wiki page ref.", max_length=MAX_REF_CHARS),
    ] = None,
    link_type: Annotated[
        Literal["documents", "implements", "decided_in", "supersedes", "see_also"] | None,
        Field(description="With add: read 'ref <link_type> other_ref', e.g. a page documents an issue."),
    ] = None,
    edge: Annotated[
        str | None,
        Field(
            description="An edge id from specivo_get_links: link:12 to remove, mention:31 to confirm or reject.",
            max_length=40,
        ),
    ] = None,
) -> str:
    """Add or remove a typed link between an issue and a wiki page, or two pages; confirm or reject an edge.

    ``add`` stores a typed link from ``ref`` to ``other_ref`` with
    ``link_type``: ``documents`` (a page describes an issue), ``implements``
    (an issue builds what a page specifies), ``decided_in`` (a decision was
    made there), ``supersedes`` (replaces an older page or issue) or
    ``see_also``. ``specivo_get_links`` lists it from both ends as kind
    ``typed_link`` with provenance ``agent``. Two issues are linked by a
    relation instead (``specivo_add_relation``). A pair already linked, either
    way round, answers "Already linked" and changes nothing.

    ``remove`` deletes one: by ``edge`` (``link:12``), or the link between
    ``ref`` and ``other_ref``; when there is none it says so. ``confirm`` and
    ``reject`` take the ``edge`` of a link a rule or a model made (a reject
    works on concept mentions only), as ``POST /api/v1/links/confirm/``.

    Adding and removing need ``edit_issues`` on an issue ``ref`` or
    ``manage_wiki`` on a page ``ref`` (the link's source); confirming also
    needs the project setting ``ai_agent_confirm``. An item you may not see
    answers like a missing one. A service account working for a person may
    do only what that person may.
    """
    async with _get_session_and_user() as (session, user):
        return await _link(session, user, op, ref, other_ref, link_type, edge)


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_context_pack"],
    summary=(
        "Call before coding: what to read for an issue, page or decision, ranked (specs, decisions, issues, "
        "people), with why and excerpts, within budget_tokens."
    ),
    params={"ref": "", "budget_tokens": "", "sections": "", "as_of": "", "format": ""},
)
async def specivo_context_pack(
    ref: Annotated[
        str,
        Field(
            description="An issue (ACME-12), a wiki page (wiki:ACME/<slug>) or a decision (decision:ACME/<number>).",
            max_length=MAX_REF_CHARS,
        ),
    ],
    budget_tokens: Annotated[
        int,
        Field(
            description="Tokens the items may cost at most (characters / 4).",
            ge=CONTEXT_PACK_MIN_BUDGET,
            le=CONTEXT_PACK_MAX_BUDGET,
        ),
    ] = CONTEXT_PACK_DEFAULT_BUDGET,
    sections: Annotated[
        list[Annotated[str, StringConstraints(max_length=20)]] | None,
        Field(
            description=(
                "Only these sections (default: all): specs, decisions, issues, passages, glossary, people, suggested."
            ),
            max_length=10,
        ),
    ] = None,
    as_of: Annotated[str | None, Field(description=WINDOW_DOCS[AS_OF])] = None,
    format: Annotated[
        Literal["json", "compact"],
        Field(description="'json' (default; one content block) or 'compact' (one line per item)."),
    ] = "json",
) -> str:
    """What to read before working on an issue, a wiki page or a decision, most useful first.

    Sections, in order: ``specs`` (wiki pages), ``decisions``, ``issues``,
    ``passages`` (quotes of meetings that discussed it, for meetings you may
    open: meeting, speaker, date, time and the excerpt), ``glossary`` (concepts
    the item mentions), ``people`` (assignee and the project's people edges)
    and, with an embedding model, ``suggested`` (similar items, not linked).
    Items come from the item's links (one hop; two over typed links,
    decisions and parent/child), ranked by kind, provenance, recency and hop.
    Each has ``ref``, ``url``, ``title``, ``updated_at``, ``why`` (the edges
    on the way), ``provenance`` / ``state`` (confirmed or unconfirmed),
    ``excerpt`` and ``tokens``; ``omitted`` counts per section what the budget
    left out, ``gaps`` the sections that are off. Only what you may see is
    used; a ref you may not open is not found, like a missing one.

    ``json`` returns the pack as one content block; ``compact`` one line per
    item with its excerpt in a content block below it. Follow up with
    ``specivo_show_issue`` or ``specivo_read_wiki``.
    """
    async with _get_session_and_user(replica_read=True) as (session, user):
        return await _context_pack(session, user, ref, budget_tokens, sections, as_of, format)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_resolve_refs"],
    summary=(
        "Check cited refs (ACME-12#3, wiki:ACME/slug, meeting:ACME/12#p41): visible, url, updated_at, "
        "changed since. Hidden = missing."
    ),
    params={
        "refs": f"Up to {RESOLVE_REFS_MAX} refs.",
        "since": "ISO date/time for changed.",
    },
)
async def specivo_resolve_refs(
    refs: Annotated[
        list[Annotated[str, StringConstraints(max_length=MAX_REF_CHARS)]],
        Field(
            description=(
                f"Up to {RESOLVE_REFS_MAX} refs: issues (ACME-12), comments (ACME-12#3, wiki:ACME/slug#2), wiki pages "
                "(wiki:ACME/<slug>), meetings (meeting:ACME/12) and their passages (meeting:ACME/12#p41), "
                "decisions (decision:ACME/12), files (attachment:7), commits (commit:<sha>), pull requests "
                "(pr:5), versions (version:ACME/1.4.0), sprints (sprint:ACME/<name>) and recurring patterns "
                "(pattern:ACME/3). A renamed project's old key works too."
            ),
            min_length=1,
            max_length=RESOLVE_REFS_MAX,
        ),
    ],
    since: Annotated[
        str | None,
        Field(description=("Each visible ref gets changed = updated after this time. " + WINDOW_DOCS[SINCE])),
    ] = None,
) -> str:
    """Check the refs you are about to cite: may you still open each one, and did it change since a time?

    Returns JSON ``{"refs": [...], "since": ...}`` with one entry per ref, in
    order: ``ref`` (as sent), ``visible``, and for a visible ref ``url``,
    ``updated_at``, ``changed`` (with ``since``) and ``current`` when its ref
    is now another one (a renamed project or page, a moved issue: cite that
    one instead). A ref you may not open answers exactly like one that does not
    exist: ``visible: false`` and nothing else. ``error`` marks a text that is
    no ref this tool reads: ``malformed``, ``unknown_type``,
    ``anchor_not_allowed`` or ``unsupported_time`` (an ``@<time>`` ending,
    reserved for later).

    Refs are those the other tools print: ``ACME-12`` (``ACME-12#3`` is its
    comment 3), ``wiki:ACME/<slug>`` (``#2`` a comment), ``meeting:ACME/12``
    (``#p41`` its passage 41), ``decision:ACME/12``, ``attachment:7``,
    ``commit:<sha>``, ``pr:5``, and the agenda's ``version:ACME/1.4.0``,
    ``sprint:ACME/<name>`` (by name or id) and ``pattern:ACME/3``. A file, commit or pull request is visible
    through the issue, comment or page it belongs to. A meeting changes with
    its transcript too. Read-only; at most 100 refs per call.
    """
    async with _get_session_and_user(replica_read=True) as (session, user):
        return await _resolve_refs(session, user, refs, since)
