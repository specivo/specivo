"""Offline replay of searches against two set-ups: the check before an embedding model cutover.

Each query is run twice as its user (their visibility today): with the
baseline set-up (the default model and, unless given, the query's logged mode)
and with the candidate (another model, such as the one being built for a
replacement, and/or another mode). The two top-k rankings are compared with
each other (overlap, rank change) and with labels: the results opened after
a logged search (weak labels), or the graded refs of a hand-made golden set.
Metrics: :mod:`specivo.services.search_eval_metrics`. Logged searches:
:mod:`specivo.services.search_eval_logged`. The command line:
``specivo.cli.eval_search``.

The report names search ids, never query text; per-query lines are optional.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.services import search_trace
from specivo.services.entity_link_types import resolve_item_ref
from specivo.services.search_eval_logged import LoggedSearch
from specivo.services.search_eval_metrics import GroupScores, reciprocal_rank
from specivo.services.search_impressions import ref_of
from specivo.services.search_service import SearchService

MODES = ("keyword", "semantic", "hybrid")
SCOPES = ("all", "issues", "wiki", "comments", "attachments", "decisions")
#: The group every query counts in, besides its actor kind.
ALL = "all"

_search = SearchService()


@dataclass(frozen=True, slots=True)
class Setup:
    """A way to rank: a model (None: the default one) and a mode (None: each query's own)."""

    label: str
    model: EmbeddingModel | None = None
    mode: str | None = None

    def describe(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "model": self.model.name if self.model is not None else "(default)",
            "mode": self.mode or "(logged)",
        }


@dataclass(frozen=True, slots=True)
class Query:
    """One query to run: its text, user, scope and labels (ref to gain)."""

    key: str
    text: str
    user: User
    mode: str
    group: str
    scope: str = "all"
    project_id: int | None = None
    labels: dict[str, float] = field(default_factory=dict)


async def ranked_refs(session: AsyncSession, query: Query, setup: Setup, k: int) -> list[str]:
    """The top *k* refs *query* gets with *setup*, as its user."""
    mode = setup.mode or query.mode
    common: dict[str, Any] = {"user": query.user, "project_id": query.project_id, "scope": query.scope, "limit": k}
    with search_trace.using_model(setup.model):
        if mode == "hybrid":
            results = (await _search.hybrid_page(session, query.text, **common)).results
        elif mode == "semantic":
            results = (await _search.semantic_search(session, query.text, skip_count=True, **common)).results
        else:
            results, _total, _counts = await _search.search(session, query.text, skip_count=True, **common)
    return [ref_of(result) for result in results]


@dataclass(slots=True)
class Report:
    """The comparison per group of queries, what was skipped, and (optionally) one line per query."""

    k: int
    baseline: Setup
    candidate: Setup
    groups: dict[str, GroupScores] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    per_query: list[dict[str, Any]] | None = None

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "k": self.k,
            "baseline": self.baseline.describe(),
            "candidate": self.candidate.describe(),
            "groups": {name: group.as_dict() for name, group in sorted(self.groups.items())},
            "skipped": self.skipped,
        }
        if self.per_query is not None:
            out["queries"] = self.per_query
        return out

    def as_text(self) -> str:
        lines = [
            f"Baseline:  {json.dumps(self.baseline.describe())}",
            f"Candidate: {json.dumps(self.candidate.describe())}",
            f"k = {self.k}",
        ]
        for name, group in sorted(self.groups.items()):
            data = group.as_dict()
            lines.append("")
            lines.append(f"[{name}] {data['queries']} queries, {data['labelled_queries']} with labels")
            lines.append(
                f"  overlap@k {_fmt(data['overlap_at_k'])}   mean rank change {_fmt(data['mean_rank_change'])}"
            )
            for side in ("baseline", "candidate"):
                scores = data[side]
                lines.append(
                    f"  {side:<9}  recall@k {_fmt(scores['recall_at_k'])}   MRR {_fmt(scores['mrr'])}"
                    f"   nDCG@k {_fmt(scores['ndcg_at_k'])}"
                )
        if self.skipped:
            lines.append("")
            lines.append("Skipped: " + ", ".join(f"{reason} {count}" for reason, count in sorted(self.skipped.items())))
        return "\n".join(lines)


def _fmt(value: object) -> str:
    return "-" if value is None else f"{value:.4f}" if isinstance(value, float) else str(value)


async def compare(
    session: AsyncSession, queries: Sequence[Query], baseline: Setup, candidate: Setup, *, k: int, per_query: bool
) -> Report:
    """Run every query with both set-ups and score them; a query that fails is skipped (``failed``)."""
    report = Report(k=k, baseline=baseline, candidate=candidate, per_query=[] if per_query else None)
    for query in queries:
        try:
            async with session.begin_nested():
                first = await ranked_refs(session, query, baseline, k)
                second = await ranked_refs(session, query, candidate, k)
        except Exception:  # noqa: BLE001 - one bad query (a timeout, a broken model) never ends the replay
            report.skip("failed")
            continue
        for name in (query.group, ALL):
            report.groups.setdefault(name, GroupScores()).add(first, second, query.labels, k)
        if report.per_query is not None:
            report.per_query.append(
                {
                    "key": query.key,
                    "group": query.group,
                    "labels": len(query.labels),
                    "baseline_rr": reciprocal_rank(first, query.labels, k),
                    "candidate_rr": reciprocal_rank(second, query.labels, k),
                    "shared": len(set(first) & set(second)),
                }
            )
    return report


async def _active_users(session: AsyncSession, user_ids: set[int]) -> dict[int, User]:
    """The active users among *user_ids*, leaving out agents whose person is not active."""
    users = {
        user.id: user
        for user in (
            await session.execute(select(User).where(User.id.in_(user_ids), User.status == "active"))
        ).scalars()
    }
    principals = {user.works_for_id for user in users.values() if user.works_for_id is not None}
    active = set(
        (await session.execute(select(User.id).where(User.id.in_(principals), User.status == "active"))).scalars()
    )
    return {uid: u for uid, u in users.items() if u.works_for_id is None or u.works_for_id in active}


async def logged_queries(session: AsyncSession, searches: Sequence[LoggedSearch]) -> tuple[list[Query], dict[str, int]]:
    """The logged searches as queries of their (active) users; searches of a gone user are counted, not run.

    An agent whose person is no longer active counts as gone too: it would see what that person may not.
    """
    users = await _active_users(session, {s.user_id for s in searches})
    queries: list[Query] = []
    skipped: dict[str, int] = {}
    for search in searches:
        user = users.get(search.user_id)
        if user is None:
            skipped["user_inactive_or_gone"] = skipped.get("user_inactive_or_gone", 0) + 1
            continue
        queries.append(
            Query(
                key=str(search.search_id),
                text=search.query,
                user=user,
                mode=search.mode if search.mode in MODES else "keyword",
                group=search.actor_kind,
                scope=search.scope if search.scope in SCOPES else "all",
                project_id=search.project_id,
                labels=dict.fromkeys(search.opened, 1.0),
            )
        )
    return queries, skipped


@dataclass(frozen=True, slots=True)
class GoldenCase:
    """One hand-labelled query: the text, the refs and their gains, an optional project, scope and mode."""

    text: str
    grades: dict[str, float]
    project_key: str | None = None
    scope: str = "all"
    mode: str = "hybrid"


def parse_golden(raw: str) -> list[GoldenCase]:
    """The golden set from JSON lines: ``query``, ``relevant`` (refs) or ``grades`` ({ref: gain}), ``project``, ...

    Optional keys: ``project``, ``scope`` (default ``all``) and ``mode`` (default ``hybrid``).

    A ref is any item ref (``ACME-12``, ``wiki:ACME/slug``, ``decision:ACME/3``)
    or a search ref (``issue:12``). Raises ``ValueError`` naming the bad line.
    """
    cases = []
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            item = json.loads(line)
            grades = {str(ref): float(gain) for ref, gain in (item.get("grades") or {}).items()}
            grades |= {str(ref): 1.0 for ref in item.get("relevant") or () if str(ref) not in grades}
            case = GoldenCase(
                text=str(item["query"]),
                grades=grades,
                project_key=item.get("project"),
                scope=item.get("scope", "all"),
                mode=item.get("mode", "hybrid"),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"line {number}: {exc}") from exc
        if not case.text.strip() or not case.grades or case.scope not in SCOPES or case.mode not in MODES:
            raise ValueError(f"line {number}: needs a query, labelled refs, a known scope and mode")
        cases.append(case)
    return cases


_SEARCH_TYPES = {"issue": "issue", "wiki_page": "wiki", "decision": "decision"}


async def search_ref(session: AsyncSession, user: User, ref: str) -> str | None:
    """*ref* as the replay compares it (``issue:12``); None when it names nothing *user* may see.

    A ref already in that form (a type and a number) is taken as given, unchecked: a result the
    user may not see simply never comes back from the search, so it scores as missed.
    """
    kind, _, rest = ref.partition(":")
    if kind in ("issue", "wiki", "comment", "attachment", "decision") and rest.isdigit():
        return ref
    try:
        node_type, node_id = await resolve_item_ref(session, user, ref)
    except NotFoundError, PermissionDeniedError, ValueError:
        return None
    search_type = _SEARCH_TYPES.get(node_type)
    return f"{search_type}:{node_id}" if search_type else None


async def _project_id(session: AsyncSession, user: User, key: str) -> int | None:
    from specivo.services.project_service import ProjectService

    try:
        return (await ProjectService().get_readable_by_key(session, key, user)).id
    except NotFoundError, PermissionDeniedError:
        return None


async def golden_queries(
    session: AsyncSession, user: User, cases: Sequence[GoldenCase]
) -> tuple[list[Query], dict[str, int]]:
    """The golden cases as queries of *user*; refs that name nothing visible are dropped and counted."""
    queries: list[Query] = []
    skipped: dict[str, int] = {}
    for index, case in enumerate(cases, start=1):
        labels: dict[str, float] = {}
        for ref, gain in case.grades.items():
            resolved = await search_ref(session, user, ref)
            if resolved is None:
                skipped["unknown_ref"] = skipped.get("unknown_ref", 0) + 1
            else:
                labels[resolved] = gain
        project_id = await _project_id(session, user, case.project_key) if case.project_key else None
        if case.project_key and project_id is None:
            skipped["unknown_project"] = skipped.get("unknown_project", 0) + 1
            continue
        queries.append(
            Query(
                key=f"golden:{index}",
                text=case.text,
                user=user,
                mode=case.mode,
                group="golden",
                scope=case.scope,
                project_id=project_id,
                labels=labels,
            )
        )
    return queries, skipped
