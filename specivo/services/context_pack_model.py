"""The context pack's shapes: an item line, a section, the pack, and the registry of sections.

Sections come from :data:`SECTIONS`, in order. Each :class:`Section` has a
name, a share of the token budget, an optional project module it needs
(skipped with a typed gap when that module is off in the root's project)
and a ``collect`` coroutine that turns the reader's
:class:`PackContext` into ranked :class:`PackItem` lines. Nothing about a
section lives in the REST route or the MCP tool, so a later feature adds a
section (meeting passages, conversation quotes) with
:func:`register_section`, and the briefing pack reuses the same registry
with other subjects.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.context_pack_excerpt import ItemText
from specivo.services.context_pack_gather import Neighbourhood
from specivo.services.entity_link_model import LinkNode, NodeKey

#: What every answer says about how ``tokens`` were counted.
ESTIMATE_RULE = "chars/4"


@dataclass(slots=True)
class PackItem:
    """One line of a pack: what to read, why it is there, and what it costs."""

    ref: str
    type: str
    title: str
    status: str | None
    url: str | None
    updated_at: datetime | None
    why: list[str]
    provenance: dict[str, Any] | None
    state: str
    score: float
    hop: int
    excerpt: str
    tokens: int = 0
    suggested: bool = False
    rank: int | None = None
    # A quote: the meeting or the chat, its date, the excerpt's parts, the first speaker and time.
    citation: dict[str, Any] | None = None
    # The issue, page or decision whose own text the excerpt quotes, still unread: the excerpt is
    # empty and ``tokens`` the line's cost without it until ``context_pack_bodies`` reads it. Not shown.
    body: NodeKey | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ref": self.ref,
            "type": self.type,
            "title": self.title,
            "status": self.status,
            "url": self.url,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "rank": self.rank,
            "score": self.score,
            "hop": self.hop,
            "why": self.why,
            "provenance": self.provenance,
            "state": self.state,
            "excerpt": self.excerpt,
            "tokens": self.tokens,
        }
        if self.suggested:
            out["suggested"] = True
        if self.citation is not None:
            out["citation"] = self.citation
        return out


@dataclass(slots=True)
class PackContext:
    """What a section collects from: the reader, the root and its neighbourhood, read once per pack."""

    session: AsyncSession
    user: User
    root: NodeKey
    hood: Neighbourhood
    project: Project
    window: TimeWindow
    now: datetime
    # The own text and last change of each issue, page and decision of the neighbourhood.
    texts: dict[NodeKey, ItemText] = field(default_factory=dict)
    # AI level 1: the centred cosine of each item with a vector to the root.
    centred: dict[NodeKey, float] = field(default_factory=dict)
    level: int = 0
    # How the root is named in text (its ref, key, title): what a page's excerpt looks for.
    root_names: list[str] = field(default_factory=list)

    @property
    def root_node(self) -> LinkNode:
        return self.hood.root


Collect = Callable[[PackContext], Awaitable[list[PackItem]]]
#: Whether a section applies to this pack: True; False to leave it out without a word (a level it needs);
#: or a gap code to leave it out and say why (a setting that is off).
Applies = Callable[[PackContext], bool | str]


@dataclass(frozen=True, slots=True)
class Section:
    name: str
    share: float
    collect: Collect
    # A project module the section needs in the root's project (``wiki``); off: a ``module_off`` gap.
    module: str | None = None
    applies: Applies | None = None


@dataclass(frozen=True, slots=True)
class Gap:
    """Something the pack could not hold, of a kind the reader may know about; never a hidden item."""

    section: str
    code: str
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out = {"section": self.section, "code": self.code}
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass(slots=True)
class PackSection:
    name: str
    items: list[PackItem]
    omitted: int
    tokens: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "items": [item.as_dict() for item in self.items],
            "omitted": self.omitted,
            "tokens": self.tokens,
        }


@dataclass(slots=True)
class ContextPack:
    root: NodeKey
    subject: LinkNode
    reader: str
    generated_at: datetime
    window: TimeWindow
    budget_tokens: int
    ai_level: int
    sections: list[PackSection]
    gaps: list[Gap]
    truncated: bool = False

    @property
    def used_tokens(self) -> int:
        return sum(section.tokens for section in self.sections)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "subject": {
                "ref": self.subject.ref,
                "type": self.subject.type,
                "title": self.subject.title,
                "status": self.subject.status,
                "url": self.subject.url,
                "project": self.subject.project,
            },
            "reader": self.reader,
            "generated_at": self.generated_at.isoformat(),
            "budget_tokens": self.budget_tokens,
            "used_tokens": self.used_tokens,
            "token_estimate": ESTIMATE_RULE,
            "ai_level": self.ai_level,
            "sections": [section.as_dict() for section in self.sections],
            "gaps": [gap.as_dict() for gap in self.gaps],
            "truncated": self.truncated,
        }
        out.update(self.window.echo())
        return out


#: The sections, in the order they are listed and their budget is spent.
SECTIONS: dict[str, Section] = {}


def register_section(section: Section, *, before: str | None = None) -> None:
    """Add *section* (or replace the one of its name, keeping its place); *before* puts a new one ahead of another."""
    if section.name in SECTIONS or before is None or before not in SECTIONS:
        SECTIONS[section.name] = section
        return
    entries = list(SECTIONS.items())
    SECTIONS.clear()
    for name, existing in entries:
        if name == before:
            SECTIONS[section.name] = section
        SECTIONS[name] = existing
