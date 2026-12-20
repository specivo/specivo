"""Structure check for the current change: only what it added or made worse.

``make complexity`` reports the whole package, so a new problem drowns in old
debt. This script compares the Python files under ``specivo/`` that changed
since the merge base with ``BASE`` (committed, staged, unstaged and untracked
work alike) against their version on the base, and lists:

  * functions above cognitive complexity 15 that are new or got more complex;
  * added ``# noqa`` markers for the complexity rules (C901, PLR09xx);
  * modules over the line limit that grew.

It is a prompt for judgement, not a gate: it exits 0 whatever it finds (2 if
git fails, for example on an unknown base). Run it once the
code and its tests are written, before the first test run, and fix what will
keep growing (see the "Structure check" step of the feature workflow).

Usage: ``uv run python scripts/complexity_diff.py [--base release/x.y.z]``
(``make complexity-diff`` passes ``BASE``).
"""

from __future__ import annotations

import argparse
import ast
import io
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass

from complexipy import code_complexity

PACKAGE = "specivo"
DEFAULT_MAX_COMPLEXITY = 15
DEFAULT_MAX_LINES = 800
_NOQA_COMPLEXITY = re.compile(r"#\s*noqa\b[^#]*\b(C901|PLR09\d\d)\b")


@dataclass(frozen=True)
class Finding:
    path: str
    message: str
    line: int | None = None

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where}: {self.message}"


def _git(*args: str) -> str:
    # A developer tool: git from PATH, with arguments built by this script.
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def default_base() -> str:
    """The newest local release branch, as the Makefile's ``BASE``."""
    out = _git("for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads/release/*")
    return out.split("\n", 1)[0].strip()


@dataclass(frozen=True)
class Changes:
    """The change since the merge base.

    ``files`` maps each changed file to its path on the base (the old name of a
    renamed file, None for a new one). ``touched`` maps each base path the
    change modified, renamed or deleted to its path now (None if deleted):
    code that moved out of those files into another one is not new.
    """

    files: dict[str, str | None]
    touched: dict[str, str | None]


def parse_name_status(name_status: str, untracked: Iterable[str] = ()) -> Changes:
    """Read ``git diff --name-status -M -z`` output (plus untracked paths)."""
    files: dict[str, str | None] = dict.fromkeys(untracked)
    touched: dict[str, str | None] = {}
    tokens = iter(name_status.split("\0"))
    for status in tokens:
        if not status:
            continue
        path = next(tokens)
        if status.startswith("R"):
            new = next(tokens)
            files[new] = path
            touched[path] = new
        elif status.startswith("C"):
            files[next(tokens)] = None  # a copy is new code; its source did not change
        elif status == "A":
            files[path] = None
        elif status == "D":
            touched[path] = None
        else:
            files[path] = path
            touched[path] = path
    return Changes(files, touched)


def changes_since(merge_base: str) -> Changes:
    """Python files under the package changed since ``merge_base``, untracked included."""
    pathspec = f"{PACKAGE}/*.py"
    name_status = _git("diff", "--name-status", "-M", "-z", merge_base, "--", pathspec)
    untracked = _git("ls-files", "--others", "--exclude-standard", "-z", "--", pathspec)
    return parse_name_status(name_status, filter(None, untracked.split("\0")))


def base_source(merge_base: str, path: str | None) -> str | None:
    """The file as it was on the merge base, or None for a new file."""
    if path is None:
        return None
    try:
        return _git("show", f"{merge_base}:{path}")
    except subprocess.CalledProcessError:
        return None


def head_source(path: str | None) -> str | None:
    """The file as it is in the working tree, or None if it is gone."""
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class Baseline:
    """Code the change took out of the files it touched.

    A function or line that left one touched file and shows up in another one
    moved; it is not new. A name that is still in its own file did not move,
    so a new function that only shares its name is still reported.
    """

    complexities: dict[str, int]
    lines: frozenset[str]

    @classmethod
    def of(cls, touched: Iterable[tuple[str, str | None]]) -> Baseline:
        """Build it from (base source, current source or None) pairs."""
        complexities: dict[str, int] = {}
        lines: set[str] = set()
        for base, head in touched:
            kept = _complexities(head) if head is not None else {}
            for name, (score, _line) in _complexities(base).items():
                if name not in kept:
                    complexities[name] = max(score, complexities.get(name, 0))
            kept_lines = {line.strip() for line in (head or "").splitlines()}
            lines.update(line.strip() for line in base.splitlines() if line.strip() not in kept_lines)
        return cls(complexities, frozenset(lines))


EMPTY_BASELINE = Baseline({}, frozenset())


class _FunctionScores(ast.NodeVisitor):
    """Score each definition, including local functions that complexipy folds into their parent."""

    def __init__(self, source: str) -> None:
        self.lines = io.StringIO(source, newline=None).readlines()
        self.native_scores = {
            (function.name.replace("::", "."), function.line_end): function
            for function in code_complexity(source, no_ignore=True, with_plans=False).functions
        }
        self.scope: list[str] = []
        self.child_ranges: list[list[tuple[int, int]]] = [[]]
        self.scores: dict[str, tuple[int, int]] = {}

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def _local_score(
        self, name: str, node: ast.FunctionDef | ast.AsyncFunctionDef, children: list[tuple[int, int]]
    ) -> int:
        function = self.native_scores.get((name, node.end_lineno))
        offset = 0
        if function is None:
            # Wrap an indented definition without rewriting its control flow
            # or stripping indentation from multiline strings.
            local = "".join(self.lines[node.lineno - 1 : node.end_lineno])
            wrapped = local[0].isspace()
            source = f"if True:\n{local}" if wrapped else local
            function = code_complexity(source, no_ignore=True, with_plans=False).functions[0]
            offset = node.lineno - 1 - int(wrapped)
        # Subtract each direct child's contribution as scored in this function.
        # Its standalone score can be lower because the nesting depth resets.
        child_score = sum(
            part.complexity
            for part in function.line_complexities
            if any(start <= part.line + offset <= end for start, end in children)
        )
        return function.complexity - child_score

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        name = ".".join([*self.scope, node.name])
        self.child_ranges.append([])
        self._visit_scope(node)
        score = self._local_score(name, node, self.child_ranges.pop())
        self.child_ranges[-1].append((node.lineno, node.end_lineno or node.lineno))
        previous = self.scores.get(name)
        if previous is None or score > previous[0]:
            self.scores[name] = (score, node.lineno)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)


def _complexities(source: str) -> dict[str, tuple[int, int]]:
    """Function name -> (complexity, line). Duplicate names keep the worst."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # Ruff reports the syntax error.
        return {}
    visitor = _FunctionScores(source)
    visitor.visit(tree)
    return visitor.scores


def function_findings(
    path: str,
    base: str | None,
    head: str,
    max_complexity: int = DEFAULT_MAX_COMPLEXITY,
    baseline: Baseline = EMPTY_BASELINE,
) -> list[Finding]:
    """Functions above the allowed cognitive complexity that are new or got more complex."""
    before = {name: score for name, (score, _line) in _complexities(base).items()} if base else {}
    findings = []
    for name, (score, line) in sorted(_complexities(head).items(), key=lambda kv: kv[1][1]):
        if score <= max_complexity:
            continue
        old = before.get(name, baseline.complexities.get(name))
        if old is None:
            change = "new"
        elif score > old:
            change = f"was {old}"
        else:
            continue
        findings.append(Finding(path, f"{name} - {score}, {change}", line))
    return findings


def noqa_findings(path: str, base: str | None, head: str, baseline: Baseline = EMPTY_BASELINE) -> list[Finding]:
    """Complexity ``noqa`` markers on lines the change added (moved lines are not added)."""
    old_lines = baseline.lines | {line.strip() for line in (base or "").splitlines()}
    return [
        Finding(path, match.group(0).strip(), number)
        for number, line in enumerate(head.splitlines(), 1)
        if (match := _NOQA_COMPLEXITY.search(line)) and line.strip() not in old_lines
    ]


def size_finding(path: str, base: str | None, head: str, max_lines: int = DEFAULT_MAX_LINES) -> Finding | None:
    """A module over ``max_lines`` lines that the change made longer."""
    lines = len(head.splitlines())
    old = len(base.splitlines()) if base is not None else 0
    if lines <= max_lines or lines <= old:
        return None
    return Finding(path, f"{lines} lines (+{lines - old}), limit {max_lines}")


def _section(title: str, findings: Iterable[Finding]) -> int:
    items = list(findings)
    print(f"## {title}: {len(items) or 'none'}")
    for item in items:
        print(f"  {item}")
    return len(items)


def collect(
    bases: dict[str, str | None], baseline: Baseline, max_complexity: int, max_lines: int
) -> tuple[list[Finding], list[Finding], list[Finding]]:
    """Check each changed file against its base: functions, noqa, and sizes."""
    functions: list[Finding] = []
    noqa: list[Finding] = []
    sizes: list[Finding] = []
    for path, base in sorted(bases.items()):
        head = head_source(path)
        if head is None:
            continue
        functions += function_findings(path, base, head, max_complexity, baseline)
        noqa += noqa_findings(path, base, head, baseline)
        if finding := size_finding(path, base, head, max_lines):
            sizes.append(finding)
    return functions, noqa, sizes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--base", default="", help="base branch (default: newest release/*)")
    parser.add_argument(
        "--max-complexity",
        type=int,
        default=DEFAULT_MAX_COMPLEXITY,
        help="highest cognitive complexity to leave unreported (default: %(default)s)",
    )
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    args = parser.parse_args(argv)

    try:
        os.chdir(_git("rev-parse", "--show-toplevel").strip())
        base_ref = args.base or default_base()
        if not base_ref:
            print("No base branch: pass --base (or BASE=...).", file=sys.stderr)
            return 2
        merge_base = _git("merge-base", base_ref, "HEAD").strip()
        changes = changes_since(merge_base)
        baseline = Baseline.of(
            (base, head_source(head_path))
            for base_path, head_path in changes.touched.items()
            if (base := base_source(merge_base, base_path)) is not None
        )
        bases = {path: base_source(merge_base, base_path) for path, base_path in changes.files.items()}
    except subprocess.CalledProcessError as exc:
        print(f"git {' '.join(exc.cmd[1:])} failed: {exc.stderr.strip()}", file=sys.stderr)
        return 2
    print(f"Structure check against {base_ref} ({merge_base[:10]}): {len(changes.files)} changed module(s)\n")

    functions, noqa, sizes = collect(bases, baseline, args.max_complexity, args.max_lines)

    total = _section(
        f"Functions above cognitive complexity {args.max_complexity} that are new or more complex", functions
    )
    total += _section("New complexity noqa (not allowed in new code)", noqa)
    total += _section(f"Modules over {args.max_lines} lines that grew", sizes)
    print(
        f"\n{total} item(s) to judge. Fix what will keep growing; leave flat, linear code and untouched old debt."
        if total
        else "\nNothing to fix."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
