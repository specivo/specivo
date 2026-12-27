"""The pure parts of the mirror load check: reading a plan, and what counts as a miss."""

from __future__ import annotations

from typing import Any

import pytest

from bench.mirror import data, forge, plans, run

pytestmark = pytest.mark.unit

_REPOSITORY = data.Repository(1, 2, "LOAD0", "0b0e", "acme/widgets-0", "s" * 32, 7000)


def _seq_scan(rows: int, filtered: int, table: str = "mirrored_issues") -> dict[str, Any]:
    return {
        "Node Type": "Seq Scan",
        "Relation Name": table,
        "Actual Rows": rows,
        "Actual Loops": 1,
        "Rows Removed by Filter": filtered,
    }


def _read(node: dict[str, Any]) -> plans.Plan:
    plan = plans.Plan("a step", "SELECT 1", 1.0)
    plans.read_plan(plan, node)
    return plan


class TestReadPlan:
    def test_a_sequential_scan_for_a_few_rows_is_found_below_other_nodes(self) -> None:
        plan = _read({"Node Type": "Limit", "Plans": [_seq_scan(3, 997)]})
        assert (plan.seq_scans, plan.bulk_scans, plan.rows_read) == (["mirrored_issues"], [], 1000)

    def test_a_scan_that_wants_much_of_the_table_is_a_bulk_scan(self) -> None:
        plan = _read(_seq_scan(500, 500))
        assert (plan.seq_scans, plan.bulk_scans) == ([], ["mirrored_issues"])

    def test_other_tables_do_not_count(self) -> None:
        plan = _read(_seq_scan(1, 9, table="trackers"))
        assert (plan.seq_scans, plan.rows_read) == ([], 0)

    def test_a_scan_that_never_ran_does_not_count(self) -> None:
        assert _read({**_seq_scan(0, 0), "Actual Loops": 0}).seq_scans == []


def _result(*, seq_scans: tuple[str, ...] = (), error: str | None = None, delay: float = 1.0) -> dict[str, Any]:
    plan = plans.Plan("sweep", "SELECT 1", 1.0, seq_scans=list(seq_scans), error=error)
    backlog = {
        "other_repository_to_issue_s": {"without_backlog": [0.1], "behind_each_sweep": [delay]},
        "whole_backlog_queued": {"other_repository_to_issue_s": 0.5},
    }
    return {"statements": {"plans": [plan.as_dict()]}, "load": {"backlog": backlog}}


class TestMisses:
    def test_a_good_run_misses_nothing(self) -> None:
        assert run.misses(_result()) == []

    @pytest.mark.parametrize(
        ("result", "words"),
        [
            (_result(seq_scans=("repository_deliveries",)), "sequential scan of repository_deliveries (sweep)"),
            (_result(error="ProgrammingError: no"), "no plan (sweep)"),
            (_result(delay=31.0), "31.0 s behind the backlog"),
        ],
    )
    def test_each_kind_of_miss_is_named(self, result: dict[str, Any], words: str) -> None:
        (miss,) = run.misses(result)
        assert words in miss


def test_every_parameter_of_the_loading_statements_gets_a_type() -> None:
    sql = str(data.typed("SELECT :base + g, now()::date, :repo FROM generate_series(1, :rows) g"))
    assert sql == (
        "SELECT CAST(:base AS bigint) + g, now()::date, CAST(:repo AS text)"
        " FROM generate_series(1, CAST(:rows AS int)) g"
    )


def test_the_payloads_are_what_the_provider_reads() -> None:
    from specivo.hooks.providers import get_provider

    provider = get_provider("github")
    issue = provider.parse_issue(forge.issue_payload(_REPOSITORY, 11, 12))
    assert issue is not None
    assert (issue.external_id, issue.number, issue.action) == ("11", 12, "opened")
    body, headers = forge.signed(_REPOSITORY, forge.issue_payload(_REPOSITORY, 11, 12), "d-1")
    provider.verify(headers, body, _REPOSITORY.secret)
