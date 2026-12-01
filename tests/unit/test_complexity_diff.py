"""The diff-scoped structure check in ``scripts/complexity_diff.py``.

These tests pin what the check reports as new or worse and what it leaves
alone (old debt, code moved between files), on small samples.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "complexity_diff.py"
_spec = importlib.util.spec_from_file_location("complexity_diff", _SCRIPT)
assert _spec is not None and _spec.loader is not None
cd = importlib.util.module_from_spec(_spec)
sys.modules["complexity_diff"] = cd  # dataclasses resolve annotations through sys.modules
_spec.loader.exec_module(cd)


def _branchy(name: str, branches: int, indent: str = "") -> str:
    """A function with cyclomatic complexity ``branches + 1``."""
    body = "".join(f"{indent}    if x == {i}:\n{indent}        return {i}\n" for i in range(branches))
    return f"{indent}def {name}(x):\n{body}{indent}    return -1\n"


def _messages(findings: list) -> list[str]:
    return [str(f) for f in findings]


class TestFunctionFindings:
    def test_new_function_at_grade_c_is_listed(self) -> None:
        head = _branchy("route", 11)
        assert _messages(cd.function_findings("m.py", None, head)) == ["m.py:1: route - C (12), new"]

    def test_new_function_below_the_grade_is_not_listed(self) -> None:
        assert cd.function_findings("m.py", None, _branchy("route", 9)) == []

    def test_function_that_got_worse_is_listed_with_its_old_grade(self) -> None:
        found = cd.function_findings("m.py", _branchy("route", 8), _branchy("route", 12))
        assert _messages(found) == ["m.py:1: route - C (13), was B (9)"]

    def test_old_debt_that_did_not_grow_is_left_alone(self) -> None:
        source = _branchy("route", 25)
        assert cd.function_findings("m.py", source, source) == []

    def test_method_and_closure_names_are_dotted(self) -> None:
        head = "class Service:\n" + _branchy("run", 11, "    ")
        head += "def outer():\n" + _branchy("inner", 11, "    ") + "    return inner\n"
        names = [f.message.split(" - ")[0] for f in cd.function_findings("m.py", None, head)]
        assert names == ["Service.run", "outer.inner"]

    def test_function_moved_from_another_touched_file_is_not_new(self) -> None:
        baseline = cd.Baseline.of([_branchy("route", 12)])
        assert cd.function_findings("new.py", None, _branchy("route", 12), baseline=baseline) == []

    def test_moved_function_that_also_grew_is_listed(self) -> None:
        baseline = cd.Baseline.of([_branchy("route", 11)])
        found = cd.function_findings("new.py", None, _branchy("route", 14), baseline=baseline)
        assert _messages(found) == ["new.py:1: route - C (15), was C (12)"]

    def test_min_rank_widens_the_list(self) -> None:
        assert len(cd.function_findings("m.py", None, _branchy("route", 6), min_rank="B")) == 1


class TestNoqaFindings:
    def test_added_complexity_noqa_is_listed(self) -> None:
        head = "def f(a, b, c, d, e, f, g, h, i, j, k):  # noqa: PLR0913\n    pass\n"
        assert _messages(cd.noqa_findings("m.py", "", head)) == ["m.py:1: # noqa: PLR0913"]

    def test_c901_in_a_list_of_codes_is_listed(self) -> None:
        head = "def f():  # noqa: E501, C901 - reason\n    pass\n"
        assert len(cd.noqa_findings("m.py", None, head)) == 1

    def test_other_noqa_codes_are_ignored(self) -> None:
        assert cd.noqa_findings("m.py", None, "x = 1  # noqa: S608\n") == []

    def test_existing_and_moved_noqa_lines_are_not_added(self) -> None:
        line = "def f(a, b):  # noqa: PLR0913"
        assert cd.noqa_findings("m.py", f"{line}\n", f"{line}\n") == []
        baseline = cd.Baseline.of([f"class A:\n    {line}\n        pass\n"])
        assert cd.noqa_findings("new.py", None, f"{line}\n    pass\n", baseline) == []

    def test_a_file_that_does_not_parse_is_skipped(self) -> None:
        broken = "def f(:\n"
        assert cd.Baseline.of([broken]).complexities == {}
        assert cd.function_findings("m.py", broken, broken) == []
        assert cd.maintainability_finding("m.py", broken, broken) is None


class TestSizeFinding:
    def test_module_over_the_limit_that_grew_is_listed(self) -> None:
        found = cd.size_finding("m.py", "x\n" * 790, "x\n" * 810, max_lines=800)
        assert found is not None
        assert str(found) == "m.py: 810 lines (+20), limit 800"

    def test_module_over_the_limit_that_shrank_is_left_alone(self) -> None:
        assert cd.size_finding("m.py", "x\n" * 900, "x\n" * 850, max_lines=800) is None

    def test_module_under_the_limit_is_left_alone(self) -> None:
        assert cd.size_finding("m.py", None, "x\n" * 100, max_lines=800) is None


class TestMaintainability:
    def test_simple_new_module_is_not_listed(self) -> None:
        assert cd.maintainability_finding("m.py", None, "X = 1\n") is None

    def test_unchanged_module_is_not_listed(self) -> None:
        source = _branchy("route", 30)
        assert cd.maintainability_finding("m.py", source, source) is None


class TestParseNameStatus:
    def test_statuses_map_to_files_and_touched_base_paths(self) -> None:
        name_status = "\n".join(
            [
                "M\tspecivo/a.py",
                "A\tspecivo/b.py",
                "D\tspecivo/c.py",
                "R087\tspecivo/old.py\tspecivo/new.py",
            ]
        )
        changes = cd.parse_name_status(name_status, ["specivo/untracked.py"])
        assert changes.files == {
            "specivo/untracked.py": None,
            "specivo/a.py": "specivo/a.py",
            "specivo/b.py": None,
            "specivo/new.py": "specivo/old.py",
        }
        assert changes.touched == ["specivo/a.py", "specivo/c.py", "specivo/old.py"]
