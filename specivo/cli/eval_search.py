"""Replay searches against a baseline and a candidate set-up, and compare them. Read-only.

The check before an embedding model cutover: register and backfill the new
model (``embedding-models``), replay the logged queries against it, then
activate it. Two sources of queries:

- logged searches (default): the search impressions of a period, each with
  its query text from the audit log, run again as the user who made it (a
  deactivated or deleted user's searches are skipped). Opened results are the
  labels: clicks on the web page, and for agents the issue and wiki page reads
  of the same agent session within ``--open-window-minutes``;
- a golden set (``--golden FILE``, JSON lines): ``{"query": "...",
  "relevant": ["ACME-12", "wiki:ACME/runbook"]}`` or ``"grades": {"ACME-12": 2}``,
  optionally ``"project"``, ``"scope"`` and ``"mode"``, run as ``--as LOGIN``.

The baseline is the default model with each query's logged mode (or
``--baseline-mode``); the candidate is ``--candidate-model NAME`` and/or
``--candidate-mode``. Reported per actor kind (person, agent) and overall:
overlap@k and mean rank change between the two, and recall@k, MRR and nDCG@k
of each against the labels. Per-query lines (``--per-query``) name search ids,
never query text.

It runs in a read-only database transaction with the query embedding cache
off and the query embedded in this process (``SEARCH_QUERY_EMBEDDER=local``),
so it writes nothing; run it where the model files are (``make eval-search``
runs it in the embeddings service).

Exit status: 0 when every query ran, 1 when some were skipped or the run
failed, 2 for bad arguments.

Usage:
    python -m specivo.cli.eval_search --candidate-model e5-base --since 2026-11-01
    python -m specivo.cli.eval_search --candidate-mode semantic --actor agent --json
    python -m specivo.cli.eval_search --golden golden.jsonl --as alex --candidate-model e5-base
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from specivo.core.error_text import describe_error

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.search_eval import Query, Setup

logger = logging.getLogger("specivo.cli.eval_search")

MODES = ("keyword", "semantic", "hybrid")


@dataclass(frozen=True, slots=True)
class _Args:
    since: datetime
    until: datetime
    channel: str | None
    actor: str | None
    max_queries: int
    window: timedelta
    golden: str | None
    login: str | None
    baseline_mode: str | None
    candidate_model: str | None
    candidate_mode: str | None
    k: int
    as_json: bool
    per_query: bool


class _UsageError(Exception):
    """A bad argument found once the database is open (an unknown model or login)."""


async def _candidate_model(session: AsyncSession, name: str | None):
    from sqlalchemy import select

    from specivo.models.search import MODEL_RETIRED, EmbeddingModel
    from specivo.services.embedding_model_lifecycle import chunks_missing

    if name is None:
        return None
    model = await session.scalar(select(EmbeddingModel).where(EmbeddingModel.name == name))
    if model is None:
        raise _UsageError(f"No embedding model named {name!r}")
    if model.state == MODEL_RETIRED:
        raise _UsageError(f"Embedding model {name} is retired; rebuild it before replaying against it")
    missing = await chunks_missing(session, model.id)
    if missing:
        logger.warning(
            "Embedding model %s still lacks vectors for %d chunks: its results are understated", name, missing
        )
    return model


async def _queries(session: AsyncSession, args: _Args) -> tuple[list[Query], dict[str, int]]:
    from sqlalchemy import func, select

    from specivo.models.user import User
    from specivo.services import search_eval, search_eval_logged

    if args.golden is not None:
        user = await session.scalar(select(User).where(func.lower(User.login) == (args.login or "").lower()))
        if user is None or user.status != "active":
            raise _UsageError(f"No such active user: {args.login}")
        return await search_eval.golden_queries(session, user, search_eval.parse_golden(args.golden))
    period = search_eval_logged.Period(args.since, args.until, args.channel, args.actor, args.max_queries)
    searches = await search_eval_logged.load_logged(session, period)
    await search_eval_logged.add_agent_opens(session, searches, args.window)
    return await search_eval.logged_queries(session, searches)


async def _main(args: _Args) -> int:
    from sqlalchemy import text

    from specivo.core.database import get_session_factory
    from specivo.services import search_eval

    async with get_session_factory()() as session:
        # Nothing this command does may write: the database refuses it in this transaction.
        await session.execute(text("SET TRANSACTION READ ONLY"))
        try:
            candidate: Setup = search_eval.Setup(
                "candidate", await _candidate_model(session, args.candidate_model), args.candidate_mode
            )
            queries, skipped = await _queries(session, args)
        except _UsageError as exc:
            logger.error("%s", exc)
            await session.rollback()
            return 2
        baseline = search_eval.Setup("baseline", None, args.baseline_mode)
        report = await search_eval.compare(session, queries, baseline, candidate, k=args.k, per_query=args.per_query)
        await session.rollback()
    for reason, count in skipped.items():
        report.skipped[reason] = report.skipped.get(reason, 0) + count
    print(json.dumps(report.as_dict(), indent=2, ensure_ascii=False) if args.as_json else report.as_text())
    return 1 if report.skipped else 0


def _day(value: str) -> datetime:
    return datetime.combine(date.fromisoformat(value), time.min, tzinfo=UTC)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Replay searches against a baseline and a candidate (read-only).")
    parser.add_argument("--since", type=_day, help="First day of logged searches (default: 30 days before --until).")
    parser.add_argument("--until", type=_day, help="Day after the last logged search (default: tomorrow, UTC).")
    parser.add_argument("--channel", choices=("web", "api", "mcp"), help="Only searches from this channel.")
    parser.add_argument("--actor", choices=("person", "agent"), help="Only searches by people, or by agents.")
    parser.add_argument("--max-queries", type=int, default=500, help="Logged searches to replay at most (500).")
    parser.add_argument(
        "--open-window-minutes", type=int, default=30, help="Agent reads after a search that count as opens (30)."
    )
    parser.add_argument("--golden", type=Path, help="A golden set (JSON lines) instead of logged searches.")
    parser.add_argument("--as", dest="login", help="The login the golden set runs as (required with --golden).")
    parser.add_argument("--baseline-mode", choices=MODES, help="Mode of the baseline (default: each query's own).")
    parser.add_argument("--candidate-model", help="Embedding model name of the candidate (default: the default model).")
    parser.add_argument("--candidate-mode", choices=MODES, help="Mode of the candidate (default: as the baseline).")
    parser.add_argument("--k", type=int, default=10, help="Cut-off of the rankings (10).")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON.")
    parser.add_argument("--per-query", action="store_true", help="Add one line per query (search ids, no query text).")
    return parser


def _parse(argv: list[str] | None) -> _Args:
    parser = _parser()
    ns = parser.parse_args(argv)
    if not 1 <= ns.k <= 100:
        parser.error("--k must be between 1 and 100")
    if not 1 <= ns.max_queries <= 100_000:
        parser.error("--max-queries must be between 1 and 100000")
    if not 1 <= ns.open_window_minutes <= 24 * 60:
        parser.error("--open-window-minutes must be between 1 and 1440")
    if ns.candidate_model is None and ns.candidate_mode is None:
        parser.error("name what the candidate changes: --candidate-model and/or --candidate-mode")
    if ns.golden is not None and (not ns.login or not ns.golden.is_file()):
        parser.error("--golden needs an existing file and --as LOGIN")
    until = ns.until or _day((datetime.now(UTC) + timedelta(days=1)).date().isoformat())
    since = ns.since or until - timedelta(days=30)
    if since >= until:
        parser.error("--since must be before --until")
    return _Args(
        since=since,
        until=until,
        channel=ns.channel,
        actor=ns.actor,
        max_queries=ns.max_queries,
        window=timedelta(minutes=ns.open_window_minutes),
        golden=ns.golden.read_text(encoding="utf-8") if ns.golden is not None else None,
        login=ns.login,
        baseline_mode=ns.baseline_mode,
        candidate_model=ns.candidate_model,
        candidate_mode=ns.candidate_mode,
        k=ns.k,
        as_json=ns.json,
        per_query=ns.per_query,
    )


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = _parse(argv)
    # Search writes nothing but the query embedding cache (Valkey): keep it off, and embed here.
    os.environ["SEARCH_QUERY_EMBEDDING_CACHE_SECONDS"] = "0"
    os.environ["SEARCH_QUERY_EMBEDDER"] = "local"
    from specivo.core.config import get_settings

    get_settings.cache_clear()
    try:
        sys.exit(asyncio.run(_main(args)))
    except ValueError as exc:
        logger.error("Bad golden set: %s", exc)
        sys.exit(2)
    except Exception as exc:  # pragma: no cover  # noqa: BLE001 - CLI boundary: report and exit non-zero
        logger.error("Replay failed: %s", describe_error(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
