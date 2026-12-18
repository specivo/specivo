"""The scale benchmark's pure parts: the scale math, the generation plan, the SQL filling and the result compare."""

from __future__ import annotations

from datetime import date
from fractions import Fraction

import pytest

from bench import compare, generate_sql, runner, scale
from bench.generate import plan_for

pytestmark = pytest.mark.unit


def _result(rows: list[tuple[str, str, float | None, str | None]], http: dict | None = None) -> dict:
    scenarios = [{"name": n, "reader": r, "p95_ms": p95, "error": err} for n, r, p95, err in rows]
    data: dict = {"scenarios": scenarios}
    if http is not None:
        data["concurrency"] = {"endpoints": http}
    return data


class TestScale:
    def test_named_scales_are_fractions_of_the_baseline(self) -> None:
        assert scale.parse_scale("1/100") == Fraction(1, 100)
        assert scale.parse_scale("full") == 1
        assert scale.parse_scale("0.002") == Fraction(1, 500)

    @pytest.mark.parametrize("value", ["0", "2", "-1/10", "lots"])
    def test_a_scale_outside_zero_to_one_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError, match="scale"):
            scale.parse_scale(value)

    def test_sizes_scale_linearly_and_keep_the_population(self) -> None:
        small, large = scale.sizes_for(Fraction(1, 100)), scale.sizes_for(Fraction(1, 10))
        assert (small.issues, large.issues) == (50_000, 500_000)
        assert large.audit_rows == 10 * small.audit_rows
        assert small.projects == large.projects == scale.PROJECTS
        assert small.tree_nodes == 1_000
        assert small.epic_children == 2_000

    def test_tiny_scales_keep_their_floors(self) -> None:
        sizes = scale.sizes_for(Fraction(1, 1_000_000))
        assert sizes.issues == 2_000
        assert sizes.journals >= 2 * sizes.issues
        assert sizes.tree_nodes == 100

    def test_disk_estimates_match_the_plan(self) -> None:
        gib = 1 << 30
        tenth = scale.estimate_bytes(scale.sizes_for(Fraction(1, 10)))["total"]
        full = scale.estimate_bytes(scale.sizes_for(Fraction(1, 1)))["total"]
        hundredth = scale.estimate_bytes(scale.sizes_for(Fraction(1, 100)))["total"]
        assert 20 * gib < tenth < 40 * gib
        assert 250 * gib < full < 350 * gib
        assert hundredth < 5 * gib

    def test_human_bytes(self) -> None:
        assert scale.human_bytes(1536) == "1.5 KB"
        assert scale.human_bytes(3 << 30) == "3.0 GB"


class TestPlan:
    def test_plan_numbers(self) -> None:
        plan = plan_for(Fraction(1, 100), 42, date(2026, 12, 18), user_base=2, role_base=6, model_id=1)
        p = plan.params
        assert p["agent_audit_rows"] + p["people_audit_rows"] == plan.sizes.audit_rows
        assert p["agent_windows"] == p["sessions_per_agent"] * plan.sizes.service_accounts
        assert p["tree_root"] == plan.sizes.epic_children + 2
        assert plan.readers == {"admin": 3, "member": 102, "broad": 8, "agent": 5003}
        assert 0 < p["comment_share"] < 1

    def test_the_plan_depends_on_its_inputs_only(self) -> None:
        args = (Fraction(1, 10), 7, date(2026, 1, 31))
        first = plan_for(*args, user_base=2, role_base=6, model_id=1)
        again = plan_for(*args, user_base=2, role_base=6, model_id=1)
        assert first.params == again.params


class TestFill:
    def test_numbers_are_put_in(self) -> None:
        assert generate_sql.fill("SELECT {a} + {b}, '{}'", {"a": 1, "b": 0.5}) == "SELECT 1 + 0.5, '{}'"

    @pytest.mark.parametrize("value", ["1; DROP TABLE users", True])
    def test_anything_but_a_number_is_refused(self, value: object) -> None:
        with pytest.raises(TypeError):
            generate_sql.fill("SELECT {a}", {"a": value})  # type: ignore[dict-item]


class TestPercentiles:
    def test_nearest_rank(self) -> None:
        samples = [float(n) for n in range(1, 21)]
        assert runner.p95(samples) == 19.0
        assert runner.p50(samples) == 10.0
        assert runner.p95([5.0]) == 5.0


class TestCompare:
    def test_growth_over_threshold_and_floor_is_a_regression(self) -> None:
        before = _result([("search.keyword.common", "admin", 100.0, None)])
        after = _result([("search.keyword.common", "admin", 140.0, None)])
        result = compare.compare(before, after, threshold=0.25, min_delta_ms=10)
        assert not result.ok
        assert result.regressions[0].key == "search.keyword.common [admin]"

    def test_small_absolute_growth_is_noise(self) -> None:
        before = _result([("wiki.page", "admin", 2.0, None)])
        after = _result([("wiki.page", "admin", 6.0, None)])
        assert compare.compare(before, after, threshold=0.25, min_delta_ms=10).ok

    def test_faster_is_an_improvement(self) -> None:
        before = _result([("audit.all_time", "admin", 900.0, None)])
        after = _result([("audit.all_time", "admin", 90.0, None)])
        result = compare.compare(before, after)
        assert result.ok
        assert [c.key for c in result.improvements] == ["audit.all_time [admin]"]

    def test_a_new_failure_is_a_regression(self) -> None:
        before = _result([("links.hub.depth1", "member", 50.0, None)])
        after = _result([("links.hub.depth1", "member", None, "InterfaceError: too many arguments")])
        result = compare.compare(before, after)
        assert not result.ok
        assert "fails now" in result.regressions[0].note

    def test_scenarios_in_one_file_only_are_listed_not_failed(self) -> None:
        before = _result([("a", "admin", 1.0, None), ("b", "admin", 1.0, None)])
        after = _result([("a", "admin", 1.0, None), ("c", "admin", 1.0, None)])
        result = compare.compare(before, after)
        assert result.ok
        assert (result.only_before, result.only_after) == (["b [admin]"], ["c [admin]"])

    def test_more_http_errors_is_a_regression(self) -> None:
        before = _result([], {"issue_list": {"p95_ms": 50.0, "errors": 0}})
        after = _result([], {"issue_list": {"p95_ms": 50.0, "errors": 3}})
        result = compare.compare(before, after)
        assert [c.key for c in result.regressions] == ["http issue_list"]

    def test_render_says_failed(self) -> None:
        before = _result([("x", "admin", 100.0, None)])
        after = _result([("x", "admin", 1000.0, None)])
        text = compare.render(compare.compare(before, after))
        assert "FAILED: 1 regression" in text
        assert "x [admin]: 100.0 -> 1,000.0 ms (x10.00)" in text
