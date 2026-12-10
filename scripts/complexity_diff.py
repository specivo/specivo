"""Structure check for the current change: only what it added or made worse.

``make complexity`` reports the whole package, so a new problem drowns in old
debt. This script compares the Python files under ``specivo/`` that changed
since the merge base with ``BASE`` (committed, staged, unstaged and untracked
work alike) against their version on the base, and lists:

  * functions graded C (cyclomatic complexity 11+) or worse that are new or
    got more complex;
  * modules whose maintainability index grade dropped, or new modules graded
    B or worse;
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
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from radon.complexity import cc_rank, cc_visit
from radon.metrics import mi_rank, mi_visit
from radon.visitors import Class, Function

PACKAGE = "specivo"
DEFAULT_MIN_RANK = "C"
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


def _blocks(source: str) -> Iterator[Function]:
    """Every function, method, nested function and nested-class method, with dotted names."""

    def walk(block: Function, name: str) -> Iterator[Function]:
        yield block._replace(name=name, classname=None)
        for closure in block.closures:
            yield from walk(closure, f"{name}.{closure.name}")

    def inner(cls: Class, prefix: str) -> Iterator[Function]:
        # Radon lists the methods of top-level classes itself, not those of nested ones.
        for nested in cls.inner_classes:
            for method in nested.methods:
                yield from walk(method, f"{prefix}.{nested.name}.{method.name}")
            yield from inner(nested, f"{prefix}.{nested.name}")

    for block in cc_visit(source):
        if isinstance(block, Class):
            yield from inner(block, block.name)
        else:
            yield from walk(block, block.fullname)


def _complexities(source: str) -> dict[str, tuple[int, int]]:
    """Function name -> (complexity, line). Duplicate names keep the worst.

    A file that does not parse yields nothing: ruff reports the syntax error.
    """
    found: dict[str, tuple[int, int]] = {}
    try:
        blocks = list(_blocks(source))
    except SyntaxError:
        return found
    for block in blocks:
        if block.name not in found or block.complexity > found[block.name][0]:
            found[block.name] = (block.complexity, block.lineno)
    return found


def function_findings(
    path: str,
    base: str | None,
    head: str,
    min_rank: str = DEFAULT_MIN_RANK,
    baseline: Baseline = EMPTY_BASELINE,
) -> list[Finding]:
    """Functions at ``min_rank`` or worse that are new or got more complex."""
    before = {name: score for name, (score, _line) in _complexities(base).items()} if base else {}
    findings = []
    for name, (score, line) in sorted(_complexities(head).items(), key=lambda kv: kv[1][1]):
        rank = cc_rank(score)
        if rank < min_rank:
            continue
        old = before.get(name, baseline.complexities.get(name))
        if old is None:
            change = "new"
        elif score > old:
            change = f"was {cc_rank(old)} ({old})"
        else:
            continue
        findings.append(Finding(path, f"{name} - {rank} ({score}), {change}", line))
    return findings


def maintainability_finding(path: str, base: str | None, head: str) -> Finding | None:
    """A module whose grade dropped, or a new module graded B or worse."""
    try:
        score = mi_visit(head, multi=True)
        old = mi_visit(base, multi=True) if base is not None else None
    except SyntaxError:
        return None
    rank = mi_rank(score)
    if old is None:
        if rank == "A":
            return None
        return Finding(path, f"new module, maintainability {rank} ({score:.1f})")
    if rank <= mi_rank(old):
        return None
    return Finding(path, f"maintainability {mi_rank(old)} ({old:.1f}) -> {rank} ({score:.1f})")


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
    bases: dict[str, str | None], baseline: Baseline, min_rank: str, max_lines: int
) -> tuple[list[Finding], list[Finding], list[Finding], list[Finding]]:
    """Check each changed file against its base: functions, modules, noqa, sizes."""
    functions: list[Finding] = []
    modules: list[Finding] = []
    noqa: list[Finding] = []
    sizes: list[Finding] = []
    for path, base in sorted(bases.items()):
        head = head_source(path)
        if head is None:
            continue
        functions += function_findings(path, base, head, min_rank, baseline)
        if finding := maintainability_finding(path, base, head):
            modules.append(finding)
        noqa += noqa_findings(path, base, head, baseline)
        if finding := size_finding(path, base, head, max_lines):
            sizes.append(finding)
    return functions, modules, noqa, sizes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--base", default="", help="base branch (default: newest release/*)")
    parser.add_argument(
        "--min-rank",
        default=DEFAULT_MIN_RANK,
        type=str.upper,
        choices=list("ABCDEF"),
        help="lowest radon grade to list",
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

    functions, modules, noqa, sizes = collect(bases, baseline, args.min_rank, args.max_lines)

    total = _section(f"Functions graded {args.min_rank}+ that are new or more complex", functions)
    total += _section("Modules with a lower maintainability grade", modules)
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
