"""Schemas for the entity link graph (``/issues/{ref}/links/``, ``/projects/{key}/wiki/{slug}/links/``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from specivo.schemas.time_window import TimeWindowOut


def _is_none(value: Any) -> bool:
    return value is None


#: An optional field that is left out when it has no value: a reader is never shown ``"by": null`` for a
#: name it may not see.
def _omitted(description: str) -> Any:
    return Field(default=None, description=description, exclude_if=_is_none)


class LinkNodeOut(BaseModel):
    """An issue, wiki page, attachment, commit or pull request, or a tag, component, metadata value, version,
    sprint or user, in a link graph."""

    model_config = {"from_attributes": True}

    ref: str = Field(
        description=(
            "ACME-12, wiki:ACME/slug, attachment:ID, commit:SHA, pr:ID, tag:ACME/name, component:ACME/value, "
            "metadata:ACME/key/value, version:ACME/name, sprint:ACME/name, concept:ACME/name or user:login"
        )
    )
    type: str = Field(
        description=(
            "issue, wiki_page, attachment, commit, pull_request, tag, component, metadata, version, sprint, user "
            "or concept"
        )
    )
    title: str
    status: str | None = Field(
        default=None,
        description=(
            "Issue status name, pull request state, version or sprint status, or a concept's kind (feature, "
            "external_system, decision, term)"
        ),
    )
    url: str | None = None
    project: str | None = Field(default=None, description="Project key of an issue, wiki page or project-level node")
    degree: int | None = Field(
        default=None,
        description=(
            "For a tag, component, metadata value, version, sprint, user or concept: the items you may see that "
            "point at it (for a concept, its mentions at or above the confidence threshold)"
        ),
    )
    status_as_of: datetime | None = Field(
        default=None, description="With as_of, on issues: status is the status the issue had at this time"
    )
    date: datetime | None = _omitted("For a meeting: when it starts; for a chat: its latest message")
    transcript: str | None = _omitted("For a meeting: its transcript's state (none, imported, verified)")


class LinkAgentOut(BaseModel):
    """The agent a link was written through: the agent session's client and the API key's label."""

    client: str | None = _omitted("The agent's client name, e.g. claude-code")
    key: str | None = _omitted("The label of the API key it used")


class LinkProvenanceOut(BaseModel):
    """Where a stored link came from and whether a person confirmed it.

    People (``by``, ``agent``, ``on_behalf_of``, ``confirmed_by``,
    ``confirmed_on_behalf_of``) are left out for a reader who may not be shown
    people (the anonymous user); a user the reader's user directory hides is
    ``a person`` in each.
    """

    origin: str = Field(
        description=(
            "person (a signed-in person), agent (an API key or MCP), text (written in a description, comment or "
            "page), rule, similarity (an accepted suggestion), llm (a model's reading), import, or unknown (older "
            "than provenance)"
        )
    )
    detail: str | None = _omitted("The rule, model or importer")
    by: str | None = _omitted(
        "Login of whoever made it; for a text link, the author of the text; a person when hidden from you"
    )
    agent: LinkAgentOut | None = _omitted("For a link written through an API key")
    on_behalf_of: str | None = _omitted(
        (
            "For an agent's, a rule's or a model's link: login of the person it acted for (a person when hidden "
            "from you), or unknown when that was not recorded"
        ),
    )
    autonomous: bool | None = _omitted("True for a run nobody started")
    confirmation: str = Field(
        description=(
            "explicit (needs no confirmation), confirmed (by a person in a signed-in session), agent_confirmed "
            "(through an API key, also on behalf of a person), confirmed_channel_unknown (accepted before "
            "provenance was recorded), unconfirmed or rejected"
        )
    )
    confirmed_by: str | None = _omitted("Login of whoever confirmed it; a person when hidden from you")
    confirmed_on_behalf_of: str | None = _omitted(
        "Login of the person an agent confirmed it for; a person when hidden from you"
    )
    confirmed_at: datetime | None = _omitted("When it was confirmed")
    rejected_by: str | None = _omitted(
        "For a rejected concept mention: login of whoever rejected it; a person when hidden"
    )
    rejected_on_behalf_of: str | None = _omitted(
        "Login of the person an agent rejected it for; a person when hidden from you"
    )
    rejected_at: datetime | None = _omitted("When it was rejected")


class LinkEdgeOut(BaseModel):
    """A link between two nodes; ``source`` and ``target`` are node refs."""

    model_config = {"from_attributes": True}

    source: str
    target: str
    kind: str = Field(
        description=(
            "Text links: wiki_link, mention, attachment_link. Typed links (an accepted suggestion): typed_link. "
            "Structured: relation, parent, child, attachment, commit, pull_request. "
            "Structured nodes: tagged, in_component, in_metadata, targets_version, in_sprint, assigned_to. "
            "Concepts (extracted by the project's AI provider): mentions. "
            "Meetings: discussed_in (an item discussed in a meeting), held_for (a meeting's version or sprint), "
            "spoke_in (a meeting's speakers, when the project shows them). "
            "Chats: discussed_in and requested_in (an item asked for in a chat), with_client (a chat's client), "
            "wrote_in (who wrote, when the project shows them); client_of (an issue's client). "
            "Suggested links: similar (only when asked for)."
        )
    )
    direction: str | None = Field(
        default=None, description="out or in, relative to the root; null for edges between two neighbours"
    )
    label: str | None = Field(
        default=None,
        description=(
            "The link text as written, when it differs from the target; for typed_link its type (documents, "
            "implements, decided_in, supersedes, see_also); for similar the similarity score, e.g. 0.874; for mentions "
            "the model's confidence, e.g. 0.85; for requested_in the state of the request"
        ),
    )
    method: Literal["embedding", "keyword"] | None = Field(default=None, description="Method for similar edges")
    relation_type: str | None = Field(default=None, description="For relations, labelled from the source's side")
    via: str | None = Field(default=None, description="The comment the link is written in, e.g. ACME-12#3")
    broken: bool = Field(default=False, description="The target does not exist; target is the ref as written")
    suggested: bool = Field(
        default=False,
        description=(
            "A suggestion, not a link anyone made: kind similar (similar content), or kind mentions below the "
            "project's confidence threshold"
        ),
    )
    passage: str | None = Field(
        default=None, description="For mentions: the passage of the issue or page that mentions the concept"
    )
    anchor: str | None = _omitted(
        "For an edge citing an excerpt of a meeting or a chat (a passage link, decided_in): its first passage, "
        "meeting:ACME/12#p34 or chat:ACME/7#p34"
    )
    excerpt: str | None = _omitted("The excerpt's passages, in time order, e.g. p34-p36, p40")
    quote: str | None = _omitted("The excerpt's words: every part, with ' … ' between parts, cut to 300 characters")
    imported: bool | None = _omitted(
        "true when a quoted message is known only from an export file somebody imported: the chat itself has not "
        "confirmed it"
    )
    at: datetime | None = Field(
        default=None,
        description=(
            "When the edge came into being: a text link when it first appeared in its text; a relation, tag, file, "
            "commit or pull request when it was added; a version, sprint, assignee or parent when the current "
            "value was set (else when the issue was created)"
        ),
    )
    id: str | None = Field(
        default=None,
        description=(
            "link:ID, relation:ID or mention:ID for an edge stored as a row (confirm and reject take it); "
            "null for edges read live (parent, child, files, commits, structured nodes, suggestions)"
        ),
    )
    provenance: LinkProvenanceOut | None = Field(
        default=None, description="Where the link came from and who confirmed it; null for edges read live"
    )


class LinkGraphOut(BaseModel):
    """The neighbours of one issue or wiki page that the reader may see."""

    root: LinkNodeOut | None
    nodes: list[LinkNodeOut]
    edges: list[LinkEdgeOut]
    truncated: bool = Field(description="True when the limit left neighbours out")
    window: TimeWindowOut | None = Field(
        default=None, description="The time window asked for (since, until or as_of), in UTC; null without one"
    )
    as_of_semantics: str | None = Field(
        default=None,
        description=(
            "With as_of: created_before, the graph shows what existed at as_of and still exists; links removed "
            "since are not brought back"
        ),
    )


class LinkSuggestionDecisionIn(BaseModel):
    """Accept or dismiss the suggested link between two items."""

    ref: str = Field(
        min_length=1,
        max_length=300,
        description="The issue (ACME-12) or wiki page (wiki:ACME/slug) the link goes from; permission is checked here",
    )
    other_ref: str = Field(min_length=1, max_length=300, description="The other end: an issue or wiki page ref")
    link_type: str | None = Field(
        default=None,
        max_length=20,
        description=(
            "When accepting. Two issues: a relation type, read 'ref <type> other_ref' (default relates). An issue "
            "and a page, or two pages: documents, implements, decided_in, supersedes or see_also (default see_also)"
        ),
    )


class LinkSuggestionDecisionOut(BaseModel):
    """What accepting or dismissing a suggested link did."""

    op: str = Field(description="accept or dismiss")
    status: str = Field(description="accepted or dismissed")
    ref: str
    other_ref: str
    link_kind: str | None = Field(default=None, description="relation or typed_link, when accepted")
    link_type: str | None = Field(default=None, description="The relation type or typed link type, when accepted")
    relation_id: int | None = Field(default=None, description="The relation created between two issues")
    message: str


class LinkReviewIn(BaseModel):
    """The stored link to confirm or reject."""

    edge: str = Field(min_length=1, max_length=40, description="The edge id from a link graph read, e.g. mention:31")


class LinkReviewOut(BaseModel):
    """A confirmed or rejected link, as it is now."""

    op: str = Field(description="confirm or reject")
    edge: str
    changed: bool = Field(description="False when the link was already in that state")
    provenance: LinkProvenanceOut


class TypedLinkIn(BaseModel):
    """A typed link to add between an issue and a wiki page, or two pages."""

    source: str = Field(
        min_length=1,
        max_length=300,
        description="The issue (ACME-12) or wiki page (wiki:ACME/slug) the link goes from; permission is checked here",
    )
    target: str = Field(min_length=1, max_length=300, description="The other end: an issue or wiki page ref")
    link_type: str = Field(
        min_length=1,
        max_length=20,
        description="documents, implements, decided_in, supersedes or see_also, read 'source <type> target'",
    )


class TypedLinkOut(BaseModel):
    """A typed link as stored, with its provenance."""

    id: str = Field(description="The edge id, e.g. link:12 (DELETE /api/v1/links/{id}/ takes it)")
    source: str
    target: str
    kind: str = Field(default="typed_link")
    link_type: str
    provenance: LinkProvenanceOut
