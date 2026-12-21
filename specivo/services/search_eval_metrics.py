"""Ranking metrics of the search replay: recall@k, MRR, nDCG@k, overlap and rank change. No database.

A ranking is a list of refs (``issue:12``), best first. Labels are a mapping
of ref to gain: the opened results of a logged search (gain 1 each), or the
graded refs of a golden set. A metric against labels is None when there are
no labels: such a query says nothing about it and is left out of the mean.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


def recall_at_k(ranked: Sequence[str], labels: Mapping[str, float], k: int) -> float | None:
    """The share of the labelled refs found in the top *k*."""
    relevant = {ref for ref, gain in labels.items() if gain > 0}
    if not relevant:
        return None
    return len(relevant & set(ranked[:k])) / len(relevant)


def reciprocal_rank(ranked: Sequence[str], labels: Mapping[str, float], k: int) -> float | None:
    """1 / the rank of the first labelled ref within the top *k* (0 when none is there)."""
    relevant = {ref for ref, gain in labels.items() if gain > 0}
    if not relevant:
        return None
    for index, ref in enumerate(ranked[:k], start=1):
        if ref in relevant:
            return 1.0 / index
    return 0.0


def _dcg(gains: Sequence[float]) -> float:
    return sum((2**gain - 1) / math.log2(index + 1) for index, gain in enumerate(gains, start=1))


def ndcg_at_k(ranked: Sequence[str], labels: Mapping[str, float], k: int) -> float | None:
    """Normalised discounted cumulative gain of the top *k* (exponential gain)."""
    ideal = sorted((gain for gain in labels.values() if gain > 0), reverse=True)[:k]
    if not ideal:
        return None
    return _dcg([labels.get(ref, 0.0) for ref in ranked[:k]]) / _dcg(ideal)


def overlap_at_k(first: Sequence[str], second: Sequence[str], k: int) -> float | None:
    """How much of the larger top *k* the two rankings share (1 = the same set); None when both are empty."""
    top_first, top_second = set(first[:k]), set(second[:k])
    size = max(len(top_first), len(top_second))
    if size == 0:
        return None
    return len(top_first & top_second) / size


def mean_rank_change(first: Sequence[str], second: Sequence[str], k: int) -> float | None:
    """The mean distance in rank of the refs both top *k* hold; None when they share none."""
    position = {ref: index for index, ref in enumerate(second[:k])}
    moves = [abs(index - position[ref]) for index, ref in enumerate(first[:k]) if ref in position]
    return sum(moves) / len(moves) if moves else None


@dataclass(slots=True)
class Mean:
    """A running mean that skips None (a query with nothing to say about the metric)."""

    total: float = 0.0
    count: int = 0

    def add(self, value: float | None) -> None:
        if value is not None:
            self.total += value
            self.count += 1

    @property
    def value(self) -> float | None:
        return round(self.total / self.count, 4) if self.count else None


@dataclass(slots=True)
class SetupScores:
    """One set-up's means against the labels."""

    recall: Mean = field(default_factory=Mean)
    mrr: Mean = field(default_factory=Mean)
    ndcg: Mean = field(default_factory=Mean)

    def add(self, ranked: Sequence[str], labels: Mapping[str, float], k: int) -> None:
        self.recall.add(recall_at_k(ranked, labels, k))
        self.mrr.add(reciprocal_rank(ranked, labels, k))
        self.ndcg.add(ndcg_at_k(ranked, labels, k))

    def as_dict(self) -> dict[str, float | None]:
        return {"recall_at_k": self.recall.value, "mrr": self.mrr.value, "ndcg_at_k": self.ndcg.value}


@dataclass(slots=True)
class GroupScores:
    """The comparison of two set-ups over a group of queries (one actor kind, or all of them)."""

    queries: int = 0
    labelled: int = 0
    overlap: Mean = field(default_factory=Mean)
    rank_change: Mean = field(default_factory=Mean)
    baseline: SetupScores = field(default_factory=SetupScores)
    candidate: SetupScores = field(default_factory=SetupScores)

    def add(self, baseline: Sequence[str], candidate: Sequence[str], labels: Mapping[str, float], k: int) -> None:
        self.queries += 1
        self.labelled += 1 if any(gain > 0 for gain in labels.values()) else 0
        self.overlap.add(overlap_at_k(baseline, candidate, k))
        self.rank_change.add(mean_rank_change(baseline, candidate, k))
        self.baseline.add(baseline, labels, k)
        self.candidate.add(candidate, labels, k)

    def as_dict(self) -> dict[str, Any]:
        return {
            "queries": self.queries,
            "labelled_queries": self.labelled,
            "overlap_at_k": self.overlap.value,
            "mean_rank_change": self.rank_change.value,
            "baseline": self.baseline.as_dict(),
            "candidate": self.candidate.as_dict(),
        }
