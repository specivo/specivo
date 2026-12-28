"""The context pack's ranking: one score per item, from the edge that reaches it, its provenance, age and hop.

``score = kind_weight x confidence x recency x hop + similarity_bonus``
(wiki "Graph Improvements", heading "10. Context pack"):

- ``kind_weight``: what the edge says about the item (:func:`kind_weight`):
  a typed ``documents`` / ``implements`` link or a decision 1.0, parent and
  child 0.8, a ``blocks`` / ``precedes`` relation 0.8 (either direction),
  ``relates`` 0.6, other relations and typed links 0.5, a text link 0.6, a
  meeting or chat that discussed the item (and its passages) 0.7, the chat
  the item was requested in 0.8, a concept 0.3; the weights are ``CONTEXT_PACK_KIND_WEIGHTS``.
- ``confidence``: the link's confirmation (:func:`confidence`): explicit or
  confirmed 1.0, agent-confirmed 0.9, unconfirmed 0.8, an unconfirmed LLM
  link its own confidence, rejected 0 (a rejected link is never read, so
  this only guards). An edge read live (parent and child, supersedes) has
  no provenance and counts 1.0.
- ``recency``: ``1 / (1 + age_days / 365)`` of the item's last change.
- ``hop``: 1.0 at one hop, 0.5 at two. Two hops multiply the weights and
  the confidences of both edges.
- ``similarity_bonus`` (AI level 1 only): ``0.3 x`` the centred cosine of
  the item to the root, never below 0.

Everything here is pure: no database, so the factor table has a unit test.
Ties break on the ref (:func:`order_key`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from specivo.core.constants import (
    CONTEXT_PACK_CONFIDENCE,
    CONTEXT_PACK_HOP_FACTORS,
    CONTEXT_PACK_KIND_WEIGHTS,
    CONTEXT_PACK_SIMILARITY_BONUS,
    CONTEXT_PACK_UNCONFIRMED_LLM_DEFAULT,
)
from specivo.models.entity_link import KIND_ATTACHMENT_LINK, KIND_MENTION, KIND_WIKI_LINK
from specivo.models.provenance import ORIGIN_LLM
from specivo.services.entity_link_decisions import DECISION_KINDS

#: Relation types read as the type their family is weighted by (a relation reads from either end).
_RELATION_FAMILY = {"blocked": "blocks", "follows": "precedes"}
#: A directed typed link (or ``supersedes``) entered at its target, named as seen from the root: the item
#: ``documents`` the root, so the root is ``documented_by`` it. ``see_also`` reads the same both ways.
INVERSE_LABELS = {
    "documents": "documented_by",
    "implements": "implemented_by",
    "decided_in": "decides",
    "supersedes": "superseded_by",
}
#: Edge kinds that are text links, weighted alike.
TEXT_LINK_KINDS = frozenset({KIND_WIKI_LINK, KIND_MENTION, KIND_ATTACHMENT_LINK})
#: Edge kinds weighted under another name.
_WEIGHT_OF_KIND = {"mentions": "concept", "discussed_in": "passage", "requested_in": "request"}
#: Edge kinds of the decision log: any of them reaching an item weighs as a decision.
DECISION_EDGE_KINDS = DECISION_KINDS
#: Days in the recency's year.
_YEAR_DAYS = 365.0
#: Digits a score is rounded to: the same inputs always give the same order and the same JSON.
SCORE_DIGITS = 6


@dataclass(frozen=True, slots=True)
class Step:
    """One edge on the way from the root to an item, as the ranking reads it."""

    kind: str
    # The typed link's type (``documents``), the relation's type as seen from the root, or None.
    label: str | None = None
    # The edge's provenance read shape (``link_provenance``); None for an edge read live.
    provenance: dict[str, Any] | None = None
    # A concept mention's confidence, from the edge's label.
    mention_confidence: float | None = None
    # A typed link or ``supersedes`` entered at its target: the item is the link's source.
    inbound: bool = False

    @property
    def why(self) -> str:
        """The step as seen from where it starts: ``typed_link:documents`` (it documents the item),
        ``typed_link:documented_by`` (the item documents it), ``relation:blocks``, ``superseded_by``, ``parent``, ..."""
        if self.inbound and self.kind == "supersedes":
            return INVERSE_LABELS["supersedes"]
        label = INVERSE_LABELS.get(self.label or "", self.label) if self.inbound else self.label
        return f"{self.kind}:{label}" if label else self.kind


def kind_weight(step: Step, *, to_decision: bool = False) -> float:
    """The ``kind_weight`` of the item one *step* reaches; *to_decision* when the item is a decision."""
    weights = CONTEXT_PACK_KIND_WEIGHTS
    if to_decision or step.kind in DECISION_EDGE_KINDS:
        return weights["decision"]
    if step.kind == "typed_link":
        return weights.get(f"typed_link:{step.label}", weights["typed_link"])
    if step.kind == "relation":
        family = _RELATION_FAMILY.get(step.label or "", step.label or "")
        return weights.get(f"relation:{family}", weights["relation"])
    if step.kind in TEXT_LINK_KINDS:
        return weights["text_link"]
    return weights.get(_WEIGHT_OF_KIND.get(step.kind, step.kind), weights["relation"])


def confidence(step: Step) -> float:
    """The ``confidence`` of one *step*, from its provenance; 1.0 for an edge without one."""
    shape = step.provenance
    if shape is None:
        return 1.0
    state = shape.get("confirmation", "unconfirmed")
    if state == "unconfirmed" and shape.get("origin") == ORIGIN_LLM:
        known = step.mention_confidence
        return CONTEXT_PACK_UNCONFIRMED_LLM_DEFAULT if known is None else max(0.0, min(1.0, known))
    return CONTEXT_PACK_CONFIDENCE.get(state, CONTEXT_PACK_CONFIDENCE["unconfirmed"])


def state(steps: list[Step]) -> str:
    """The provenance state a line shows: ``confirmed``, or ``unconfirmed (<origin>)`` when any step is not."""
    for step in steps:
        shape = step.provenance
        if shape is not None and shape.get("confirmation") in ("unconfirmed", "rejected"):
            return f"unconfirmed ({shape.get('origin', 'unknown')})"
    return "confirmed"


def recency(last_change: datetime | None, now: datetime) -> float:
    """``1 / (1 + age_days / 365)``; an unknown time or one after *now* counts as now."""
    if last_change is None:
        return 1.0
    moment = last_change if last_change.tzinfo is not None else last_change.replace(tzinfo=UTC)
    age_days = max(0.0, (now - moment).total_seconds() / 86_400.0)
    return 1.0 / (1.0 + age_days / _YEAR_DAYS)


def hop_factor(hop: int) -> float:
    """1.0 at one hop, 0.5 at two (and the last factor for anything farther)."""
    return CONTEXT_PACK_HOP_FACTORS[min(max(hop, 1), len(CONTEXT_PACK_HOP_FACTORS)) - 1]


def similarity_bonus(centred: float | None) -> float:
    """``0.3 x`` the centred cosine to the root, never below 0; 0 without one (AI level 0)."""
    if centred is None or centred != centred:  # NaN: a vector equal to the project's mean
        return 0.0
    return CONTEXT_PACK_SIMILARITY_BONUS * max(0.0, min(1.0, centred))


def path_score(steps: list[Step], *, to_decision: bool, last_change: datetime | None, now: datetime) -> float:
    """``kind_weight x confidence x recency x hop`` of an item reached over *steps* (one or two)."""
    weight = 1.0
    trust = 1.0
    for index, step in enumerate(steps):
        last = index == len(steps) - 1
        weight *= kind_weight(step, to_decision=to_decision and last)
        trust *= confidence(step)
    return weight * trust * recency(last_change, now) * hop_factor(len(steps))


def total(base: float, centred: float | None) -> float:
    """The final score: *base* plus the similarity bonus, rounded so that equal inputs give equal output."""
    return round(base + similarity_bonus(centred), SCORE_DIGITS)


def order_key(score: float, ref: str) -> tuple[float, str]:
    """Best first; ties break on the ref."""
    return (-score, ref)
