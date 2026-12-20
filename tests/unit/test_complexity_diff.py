"""The diff-scoped structure check in ``scripts/complexity_diff.py``.

These tests pin what the check reports as new or worse and what it leaves
alone (old debt, code moved between files), on small samples.
"""

from __future__ import annotations

import importlib.util
import subprocess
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
    """A function with one cognitive complexity point per flat conditional."""
    body = "".join(f"{indent}    if x == {i}:\n{indent}        return {i}\n" for i in range(branches))
    return f"{indent}def {name}(x):\n{body}{indent}    return -1\n"


def _messages(findings: list) -> list[str]:
    return [str(f) for f in findings]


class TestFunctionFindings:
    def test_new_function_above_the_threshold_is_listed(self) -> None:
        head = _branchy("route", 16)
        assert _messages(cd.function_findings("m.py", None, head)) == ["m.py:1: route - 16, new"]

    def test_new_function_at_the_threshold_is_not_listed(self) -> None:
        assert cd.function_findings("m.py", None, _branchy("route", 15)) == []

    def test_function_that_got_worse_is_listed_with_its_old_score(self) -> None:
        found = cd.function_findings("m.py", _branchy("route", 15), _branchy("route", 16))
        assert _messages(found) == ["m.py:1: route - 16, was 15"]

    def test_nested_control_flow_costs_more_than_separate_checks(self) -> None:
        base = _branchy("route", 2)
        head = "def route(x):\n    if x > 0:\n        if x < 5:\n            return 1\n    return -1\n"
        found = cd.function_findings("m.py", base, head, max_complexity=2)
        assert _messages(found) == ["m.py:1: route - 3, was 2"]

    def test_else_with_nested_if_retains_its_lexical_nesting(self) -> None:
        base = _branchy("route", 15)
        head = _branchy("route", 12).removesuffix("    return -1\n")
        head += "    if x > 0:\n        return 1\n    else:\n        if x < 0:\n            return 0\n"
        assert _messages(cd.function_findings("m.py", base, head)) == ["m.py:1: route - 16, was 15"]

    def test_local_definition_retains_its_lexical_nesting(self) -> None:
        head = (
            "def outer():\n"
            "    def inner(x):\n"
            "        if x > 0:\n"
            "            return 1\n"
            "        else:\n"
            "            if x < 0:\n"
            "                return 0\n"
            "    return inner\n"
        )
        assert "m.py:2: outer.inner - 4, new" in _messages(cd.function_findings("m.py", None, head, max_complexity=3))

    def test_local_definition_offsets_follow_python_newlines(self) -> None:
        head = 'TEXT = "line\u2028separator"\n' + "def outer():\n"
        head += _branchy("inner", 16, "    ") + "    return inner\n"
        assert "m.py:3: outer.inner - 16, new" in _messages(cd.function_findings("m.py", None, head))

    def test_old_debt_that_did_not_grow_is_left_alone(self) -> None:
        source = _branchy("route", 25)
        assert cd.function_findings("m.py", source, source) == []

    def test_method_and_closure_names_are_dotted(self) -> None:
        head = "class Service:\n" + _branchy("run", 16, "    ")
        head += "def outer():\n" + _branchy("inner", 16, "    ") + "    return inner\n"
        assert _messages(cd.function_findings("m.py", None, head)) == [
            "m.py:2: Service.run - 16, new",
            "m.py:37: outer.inner - 16, new",
        ]

    def test_nested_function_scores_are_subtracted_once(self) -> None:
        head = "class Service:\n" + _branchy("run", 2, "    ")
        head += _branchy("outer", 2, "        ") + _branchy("inner", 2, "            ")
        assert _messages(cd.function_findings("m.py", None, head, max_complexity=1)) == [
            "m.py:2: Service.run - 2, new",
            "m.py:8: Service.run.outer - 2, new",
            "m.py:14: Service.run.outer.inner - 2, new",
        ]

    def test_function_moved_from_another_touched_file_is_not_new(self) -> None:
        baseline = cd.Baseline.of([(_branchy("route", 16), "")])
        assert cd.function_findings("new.py", None, _branchy("route", 16), baseline=baseline) == []

    def test_same_name_still_in_its_own_file_does_not_hide_a_new_function(self) -> None:
        other = _branchy("route", 17)
        baseline = cd.Baseline.of([(other, other + "\nX = 1\n")])
        found = cd.function_findings("api.py", None, _branchy("route", 16), baseline=baseline)
        assert _messages(found) == ["api.py:1: route - 16, new"]

    def test_decorated_async_methods_of_nested_classes_are_checked(self) -> None:
        head = "class Outer:\n    class Inner:\n        @decorator\n"
        head += _branchy("run", 16, "        ").replace("def run", "async def run", 1)
        assert _messages(cd.function_findings("m.py", None, head)) == ["m.py:4: Outer.Inner.run - 16, new"]

    def test_moved_function_that_also_grew_is_listed(self) -> None:
        baseline = cd.Baseline.of([(_branchy("route", 16), None)])
        found = cd.function_findings("new.py", None, _branchy("route", 18), baseline=baseline)
        assert _messages(found) == ["new.py:1: route - 18, was 16"]

    def test_lowering_the_threshold_widens_the_list(self) -> None:
        assert len(cd.function_findings("m.py", None, _branchy("route", 6), max_complexity=5)) == 1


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
        baseline = cd.Baseline.of([(f"class A:\n    {line}\n        pass\n", None)])
        assert cd.noqa_findings("new.py", None, f"{line}\n    pass\n", baseline) == []

    def test_a_file_that_does_not_parse_is_skipped(self) -> None:
        broken = "def f(:\n"
        assert cd.Baseline.of([(broken, None)]).complexities == {}
        assert cd.function_findings("m.py", broken, broken) == []


class TestSizeFinding:
    def test_module_over_the_limit_that_grew_is_listed(self) -> None:
        found = cd.size_finding("m.py", "x\n" * 790, "x\n" * 810, max_lines=800)
        assert found is not None
        assert str(found) == "m.py: 810 lines (+20), limit 800"

    def test_module_over_the_limit_that_shrank_is_left_alone(self) -> None:
        assert cd.size_finding("m.py", "x\n" * 900, "x\n" * 850, max_lines=800) is None

    def test_module_under_the_limit_is_left_alone(self) -> None:
        assert cd.size_finding("m.py", None, "x\n" * 100, max_lines=800) is None


class TestParseNameStatus:
    def test_statuses_map_to_files_and_touched_base_paths(self) -> None:
        name_status = "\0".join(
            [
                "M", "specivo/a b.py",
                "A", "specivo/b.py",
                "D", "specivo/c.py",
                "R087", "specivo/old.py", "specivo/new.py",
                "C075", "specivo/src.py", "specivo/copy.py",
                "",
            ]
        )  # fmt: skip
        changes = cd.parse_name_status(name_status, ["specivo/untracked.py"])
        assert changes.files == {
            "specivo/untracked.py": None,
            "specivo/a b.py": "specivo/a b.py",
            "specivo/b.py": None,
            "specivo/new.py": "specivo/old.py",
            "specivo/copy.py": None,
        }
        assert changes.touched == {
            "specivo/a b.py": "specivo/a b.py",
            "specivo/c.py": None,
            "specivo/old.py": "specivo/new.py",
        }


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


class TestMain:
    @pytest.fixture
    def repo(self, tmp_path: Path) -> Path:
        _git(tmp_path, "init", "-q", "-b", "main")
        _git(tmp_path, "config", "user.email", "dev@example.com")
        _git(tmp_path, "config", "user.name", "Dev")
        (tmp_path / "specivo").mkdir()
        (tmp_path / "specivo" / "old.py").write_text(_branchy("kept", 16))
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-q", "-m", "base")
        _git(tmp_path, "branch", "release/9.9.9")
        return tmp_path

    def test_reports_uncommitted_work_when_run_from_a_subdirectory(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "specivo" / "new.py").write_text(_branchy("route", 16))
        monkeypatch.chdir(repo / "specivo")
        assert cd.main(["--base", "release/9.9.9", "--max-complexity", "15"]) == 0
        out = capsys.readouterr().out
        assert "specivo/new.py:1: route - 16, new" in out
        assert "kept" not in out

    def test_unknown_base_exits_2_without_a_traceback(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(repo)
        assert cd.main(["--base", "release/0.0.0"]) == 2
        assert "failed" in capsys.readouterr().err
