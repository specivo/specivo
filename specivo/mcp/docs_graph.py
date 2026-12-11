"""The link graph part of the agent setup guide (``specivo.mcp.docs``): its tool-table rows."""

from __future__ import annotations

#: The guide's tool-table rows of the link graph tools, in the order the table lists them.
GRAPH_TOOL_SUMMARIES: dict[str, str] = {
    "specivo_get_links": (
        "Link graph of an issue, wiki page, tag, version, sprint, component or user: backlinks, links, "
        "relations, members, extracted concepts; depth 1-2 (3 from a hub); to= finds a path; filter=; "
        "since/until/as_of date windows; format='compact'; include_suggestions=true adds suggested links"
    ),
    "specivo_link_suggestion": (
        "Accept (as a relation or a typed link) or dismiss a suggested link between two issues or wiki pages"
    ),
    "specivo_link": (
        "Add or remove a typed link (documents, implements, decided_in, supersedes, see_also) between an issue "
        "and a wiki page or two pages, without a suggestion; confirm or reject a rule's or model's edge"
    ),
    "specivo_context_pack": (
        "Call before coding: what to read for an issue, page or decision (specs, decisions, issues, glossary, "
        "people), ranked, with why and excerpts, cut to a token budget"
    ),
    "specivo_who_knows": "Who knows about an issue, page or topic: people ranked by graph edges, with evidence",
    "specivo_decisions": "A project's decision log: list, get, create, update, supersede, link, unlink",
    "specivo_glossary": (
        "A project's glossary of concepts and aliases: list, get, create, update, archive, restore, promote, merge"
    ),
    "specivo_knowledge_report": (
        "Knowledge health of a project by rule: stale pages, finished issues without docs, decisions without an "
        "issue, orphan pages, broken links; read-only, no AI"
    ),
    "specivo_dismiss_finding": "Dismiss a knowledge health finding until its facts change",
    "specivo_resolve_refs": (
        "Check refs you cite (ACME-12, ACME-12#3, wiki:ACME/slug, meeting:ACME/12#p41, decision:ACME/12, "
        "attachment:7, commit:<sha>, pr:5): "
        "still visible, url, updated_at, changed since; a hidden ref answers like a missing one"
    ),
}
