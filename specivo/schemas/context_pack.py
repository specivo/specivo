"""Schemas of ``GET /api/v1/context-pack/``: what to read before working on an issue, page or decision."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class ContextPackSubjectOut(BaseModel):
    ref: str = Field(description="The root: ACME-12, wiki:ACME/slug or decision:ACME/3")
    type: str
    title: str
    status: str | None
    url: str | None
    project: str | None


class ContextPackItemOut(BaseModel):
    ref: str = Field(description="The item's ref (the grammar specivo_resolve_refs checks), or user:<login>")
    type: str = Field(description="issue, wiki_page, decision, concept, passage (a meeting's quote) or user")
    title: str
    status: str | None
    url: str | None
    updated_at: datetime | None = Field(description="When the item last changed, when it has a time")
    rank: int | None = Field(description="Position in the whole pack by score (linked items only)")
    score: float = Field(description="kind_weight x confidence x recency x hop + similarity_bonus (people: who-knows)")
    hop: int = Field(description="1, or 2 over typed links, decisions and parent/child")
    why: list[str] = Field(
        description="The edges on the way, each read from where its step starts, e.g. "
        "['typed_link:documented_by'] (the item documents the subject) or ['parent', 'typed_link:implements']"
    )
    provenance: dict[str, Any] | None = Field(description="The last edge's provenance; null for one read live")
    state: str = Field(description="confirmed, or unconfirmed (<origin>), e.g. unconfirmed (llm)")
    excerpt: str = Field(description="Plain text: a page's section naming the root, else the start of the item")
    tokens: int = Field(description="What the line costs: characters / 4, rounded up")
    suggested: bool = Field(False, description="A suggested link (similar content), not a link")
    citation: dict[str, Any] | None = Field(
        None,
        description=(
            "For a quote: the meeting (meeting:ACME/12) or, as conversation, the chat (chat:ACME/7), its date, "
            "the excerpt's passages (p34-p36, p40), the first one's speaker and time, whether the transcript "
            "is verified (null for a chat), and whether a message is known only from an imported export file"
        ),
    )


class ContextPackSectionOut(BaseModel):
    name: str
    items: list[ContextPackItemOut] = Field(description="Best first")
    omitted: int = Field(description="Items of the section left out by the budget or the item limit")
    tokens: int


class ContextPackGapOut(BaseModel):
    section: str
    code: str = Field(description="module_off (detail: the module), ai_level_0 or as_of")
    detail: str | None = None


class ContextPackOut(BaseModel):
    subject: ContextPackSubjectOut
    reader: str = Field(description="Whose pack this is: the caller's login")
    generated_at: datetime
    budget_tokens: int
    used_tokens: int = Field(description="The sum of the items' tokens; never above budget_tokens")
    token_estimate: str = Field(description="How tokens are estimated: chars/4")
    ai_level: int = Field(description="0, or 1 with a default embedding model: similarity bonus and suggested")
    sections: list[ContextPackSectionOut]
    gaps: list[ContextPackGapOut] = Field(description="Sections left out, and why")
    truncated: bool = Field(description="A graph read was cut at its limit")
    window: dict[str, str] | None = Field(None, description="The since / until / as_of of the read, when given")
    as_of_semantics: str | None = None
