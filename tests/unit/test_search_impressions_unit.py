"""Search impressions without a database: the project rule, refs and sources, the open parser, the purge
task, the replay metrics, the golden set parser and the replay command's arguments."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from celery.schedules import crontab

from specivo.core.config import get_settings
from specivo.core.task_limits import TASK_FAMILIES, TaskFamily
from specivo.schemas.search import SearchResult
from specivo.services import search_eval_metrics as metrics
from specivo.services import search_impressions as si
from specivo.services.search_eval import parse_golden

pytestmark = pytest.mark.unit

_SID = "0193f6a2-7c00-7000-8000-000000000001"

TASK = "specivo.tasks.cleanup.purge_search_impressions"


@pytest.mark.parametrize(
    ("is_public", "settings", "allowed"),
    [
        (False, {}, False),
        (False, {"search_impressions": True}, True),
        (False, {"search_impressions": "yes"}, False),
        (True, {}, True),
        (True, {"search_impressions": False}, False),
        (True, None, True),
        (True, {"search_impressions": None}, True),
        # Anything but a bool or null fails closed, even on a public project.
        (True, {"search_impressions": "yes"}, False),
        (True, {"search_impressions": 0}, False),
    ],
)
def test_a_private_project_stores_nothing_unless_it_opts_in(is_public: bool, settings: dict | None, allowed: bool):
    assert si.project_allows(is_public, settings) is allowed


def _hit(**kw) -> SearchResult:
    return SearchResult(
        **{"result_type": "issue", "id": 7, "title": "ACME-7", "score": 0.5, "project_key": "ACME"} | kw
    )


def test_refs_are_type_and_id_never_text():
    assert si.ref_of(_hit(title="Secret plan")) == "issue:7"
    assert si.ref_of(_hit(result_type="wiki", id=3, subtitle="private-slug")) == "wiki:3"


@pytest.mark.parametrize(
    ("mode", "fts", "sem", "source"),
    [
        ("keyword", None, None, "keyword"),
        ("semantic", None, 1, "semantic"),
        ("hybrid", 1, 2, "both"),
        ("hybrid", None, 2, "semantic"),
        ("hybrid", 3, None, "keyword"),
        ("hybrid", None, None, "keyword"),
    ],
)
def test_the_source_says_which_side_found_the_hit(mode: str, fts: int | None, sem: int | None, source: str):
    assert si.source_of(_hit(fts_rank=fts, sem_rank=sem), mode) == source


def test_the_ranking_hash_is_stable_and_follows_the_set_up():
    assert si.ranking_hash("hybrid", 0.8) == si.ranking_hash("hybrid", 0.8)
    assert len(si.ranking_hash("hybrid", 0.8)) == 16
    assert si.ranking_hash("hybrid", 0.8) != si.ranking_hash("hybrid", 0.7)
    assert si.ranking_hash("hybrid", None) != si.ranking_hash("keyword", None)


def test_agents_and_service_accounts_count_as_agents():
    person = MagicMock(works_for_id=None, is_service_account=False)
    agent = MagicMock(works_for_id=4, is_service_account=False)
    service = MagicMock(works_for_id=None, is_service_account=True)
    assert [si.actor_kind(u) for u in (person, agent, service)] == ["person", "agent", "agent"]


def test_search_ids_are_uuid7():
    assert si.new_search_id().version == 7


@pytest.mark.parametrize(
    ("sid", "rank"),
    [
        (None, "1"),
        ("not-a-uuid", "1"),
        (_SID, "0"),
        (_SID, "x"),
        (_SID, "99999"),
    ],
)
def test_a_malformed_open_is_ignored(sid: str | None, rank: str):
    assert si._parse_open(sid, rank) is None


def test_a_wellformed_open_parses():
    assert si._parse_open(_SID, "3") == (uuid.UUID(_SID), 3)


# --- the purge task -----------------------------------------------------------


def test_the_purge_runs_daily_in_the_retention_family():
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["purge-search-impressions"]
    assert entry["task"] == TASK
    assert isinstance(entry["schedule"], crontab)
    assert TASK_FAMILIES[TASK] is TaskFamily.RETENTION


@asynccontextmanager
async def _lock(acquired: bool):
    yield acquired


async def _run_task(*, acquired: bool) -> tuple[int, AsyncMock]:
    from specivo.tasks.cleanup import _purge_search_impressions_async

    @asynccontextmanager
    async def fake_session():
        yield MagicMock()

    purge = AsyncMock(return_value=5)
    with (
        patch("specivo.tasks.cleanup.beat_lock", lambda *_a, **_k: _lock(acquired)),
        patch("specivo.tasks._async.task_session", fake_session),
        patch("specivo.services.search_impression_retention.purge_expired_impressions", purge),
        patch.object(get_settings(), "search_impression_retention_days", 14),
    ):
        return await _purge_search_impressions_async(), purge


async def test_the_purge_uses_the_configured_retention_under_the_lock():
    count, purge = await _run_task(acquired=True)
    assert count == 5
    assert purge.await_args is not None and purge.await_args.args[1] == 14


async def test_the_purge_skips_when_another_worker_holds_the_lock():
    count, purge = await _run_task(acquired=False)
    assert count == 0
    purge.assert_not_awaited()


def test_the_retention_has_no_keep_forever():
    from pydantic import ValidationError

    from specivo.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(secret_key="x" * 40, search_impression_retention_days=0)
    with pytest.raises(ValidationError):
        Settings(secret_key="x" * 40, search_impression_retention_days=731)


# --- metrics ------------------------------------------------------------------


def test_recall_mrr_and_ndcg_against_opens():
    ranked = ["issue:1", "issue:2", "wiki:3", "issue:4"]
    labels = {"wiki:3": 1.0, "issue:9": 1.0}
    assert metrics.recall_at_k(ranked, labels, 3) == 0.5
    assert metrics.recall_at_k(ranked, labels, 2) == 0.0
    assert metrics.reciprocal_rank(ranked, labels, 10) == pytest.approx(1 / 3)
    assert metrics.reciprocal_rank(ranked, labels, 2) == 0.0
    assert 0 < metrics.ndcg_at_k(ranked, labels, 10) < 1
    assert metrics.ndcg_at_k(["wiki:3", "issue:9"], labels, 10) == pytest.approx(1.0)


def test_a_query_without_labels_says_nothing():
    assert metrics.recall_at_k(["issue:1"], {}, 10) is None
    assert metrics.reciprocal_rank(["issue:1"], {"issue:1": 0.0}, 10) is None
    assert metrics.ndcg_at_k(["issue:1"], {}, 10) is None


def test_graded_ndcg_prefers_the_higher_grade_first():
    labels = {"issue:1": 2.0, "issue:2": 1.0}
    assert metrics.ndcg_at_k(["issue:1", "issue:2"], labels, 2) > metrics.ndcg_at_k(["issue:2", "issue:1"], labels, 2)


def test_overlap_and_rank_change():
    first = ["a", "b", "c", "d"]
    second = ["b", "a", "x", "y"]
    assert metrics.overlap_at_k(first, second, 4) == 0.5
    assert metrics.mean_rank_change(first, second, 4) == 1.0
    assert metrics.overlap_at_k([], [], 4) is None
    assert metrics.mean_rank_change(["a"], ["b"], 4) is None


def test_group_scores_skip_queries_without_labels_in_label_metrics():
    group = metrics.GroupScores()
    group.add(["a", "b"], ["b", "a"], {"a": 1.0}, 10)
    group.add(["c"], ["d"], {}, 10)
    data = group.as_dict()
    assert (data["queries"], data["labelled_queries"]) == (2, 1)
    assert data["baseline"]["mrr"] == 1.0
    assert data["candidate"]["mrr"] == 0.5
    assert data["overlap_at_k"] == 0.5


# --- golden set and the command line ------------------------------------------


def test_the_golden_set_reads_relevant_and_grades():
    cases = parse_golden(
        '# comment\n{"query": "deploy", "relevant": ["ACME-1"], "grades": {"wiki:ACME/runbook": 2}}\n'
        '{"query": "rollback", "relevant": ["issue:4"], "project": "ACME", "scope": "issues", "mode": "keyword"}\n'
    )
    assert cases[0].grades == {"wiki:ACME/runbook": 2.0, "ACME-1": 1.0}
    assert (cases[1].project_key, cases[1].scope, cases[1].mode) == ("ACME", "issues", "keyword")


@pytest.mark.parametrize(
    "line", ['{"relevant": ["A-1"]}', '{"query": "x"}', '{"query": "x", "relevant": ["A-1"], "mode": "fuzzy"}', "{"]
)
def test_a_bad_golden_line_names_its_number(line: str):
    with pytest.raises(ValueError, match="line 1"):
        parse_golden(line)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--candidate-mode", "semantic", "--k", "0"],
        ["--candidate-mode", "semantic", "--since", "2026-12-10", "--until", "2026-12-01"],
        ["--candidate-mode", "semantic", "--golden", "/nonexistent.jsonl", "--as", "alex"],
    ],
)
def test_the_replay_refuses_bad_arguments(argv: list[str]):
    from specivo.cli.eval_search import _parse

    with pytest.raises(SystemExit) as exc:
        _parse(argv)
    assert exc.value.code == 2


def test_the_replay_defaults_to_the_last_30_days():
    from specivo.cli.eval_search import _parse

    args = _parse(["--candidate-model", "e5-base"])
    assert (args.until - args.since).days == 30
    assert args.k == 10 and args.window.total_seconds() == 1800


async def test_a_failed_search_is_no_impression():
    from specivo.services import search_trace

    session = MagicMock()
    session.flush = AsyncMock()
    user = MagicMock(is_anonymous=False)
    with search_trace.tracing() as trace:
        search_trace.note_failure()
    record = si.SearchRecord(uuid.UUID(_SID), "web", "keyword", "all", [], 0, trace=trace)
    assert trace.failed
    assert await si.record(session, user, record) is False
    session.flush.assert_not_awaited()


def test_filter_names_are_the_names_in_use_only():
    from specivo.schemas.search import SearchFilters

    assert si.filter_names(None) == []
    names = si.filter_names(SearchFilters(tag_names=["infra"]))
    assert names == ["tag_names"]
