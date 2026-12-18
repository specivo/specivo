"""Compare two result files of the scale benchmark and list what got slower.

Pure logic over the JSON the runner writes (no database). A scenario regresses
when its warm p95 grew by more than the threshold *and* by more than the noise
floor in milliseconds (a 2 ms query that takes 3 ms is noise, not a +50%
regression), or when it ran before and fails now. Concurrency endpoints are
compared the same way on their p95, and on their error count.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Default allowed growth of a p95 (0.25 = 25%).
DEFAULT_THRESHOLD = 0.25
#: Default noise floor: a growth smaller than this many milliseconds is never a regression.
DEFAULT_MIN_DELTA_MS = 10.0


@dataclass(frozen=True, slots=True)
class Change:
    """One measurement in both files."""

    key: str
    before: float | None
    after: float | None
    note: str = ""

    @property
    def ratio(self) -> float | None:
        if self.before is None or self.after is None or self.before <= 0:
            return None
        return self.after / self.before


@dataclass(slots=True)
class Comparison:
    """The outcome of a comparison: regressions fail it, the rest is information."""

    regressions: list[Change] = field(default_factory=list)
    improvements: list[Change] = field(default_factory=list)
    unchanged: int = 0
    only_before: list[str] = field(default_factory=list)
    only_after: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.regressions


def scenario_key(row: dict[str, Any]) -> str:
    return f"{row['name']} [{row['reader']}]"


def _scenario_p95(result: dict[str, Any]) -> dict[str, tuple[float | None, str | None]]:
    """``key -> (warm p95 in ms, error)`` of every scenario row in *result*."""
    return {scenario_key(row): (row.get("p95_ms"), row.get("error")) for row in result.get("scenarios", [])}


def _concurrency(result: dict[str, Any]) -> dict[str, tuple[float | None, int]]:
    """``endpoint -> (p95 in ms, errors)`` of the concurrency run in *result*, if it has one."""
    run = result.get("concurrency") or {}
    return {
        f"http {name}": (stats.get("p95_ms"), int(stats.get("errors", 0)))
        for name, stats in (run.get("endpoints") or {}).items()
    }


def _grew(before: float, after: float, threshold: float, min_delta_ms: float) -> bool:
    return after > before * (1 + threshold) and after - before > min_delta_ms


def _shrank(before: float, after: float, threshold: float, min_delta_ms: float) -> bool:
    return after < before / (1 + threshold) and before - after > min_delta_ms


def _judge(
    out: Comparison, key: str, before: float | None, after: float | None, threshold: float, min_delta_ms: float
) -> None:
    if before is None or after is None:
        out.unchanged += 1
    elif _grew(before, after, threshold, min_delta_ms):
        out.regressions.append(Change(key, before, after))
    elif _shrank(before, after, threshold, min_delta_ms):
        out.improvements.append(Change(key, before, after))
    else:
        out.unchanged += 1


def compare(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    min_delta_ms: float = DEFAULT_MIN_DELTA_MS,
) -> Comparison:
    """Compare result *after* with result *before*."""
    out = Comparison()
    old, new = _scenario_p95(before), _scenario_p95(after)
    out.only_before = sorted(set(old) - set(new))
    out.only_after = sorted(set(new) - set(old))
    for key in sorted(set(old) & set(new)):
        (p95_before, error_before), (p95_after, error_after) = old[key], new[key]
        if error_after and not error_before:
            out.regressions.append(Change(key, p95_before, None, f"fails now: {error_after}"))
            continue
        _judge(out, key, p95_before, p95_after, threshold, min_delta_ms)
    old_http, new_http = _concurrency(before), _concurrency(after)
    for key in sorted(set(old_http) & set(new_http)):
        (p95_before, errors_before), (p95_after, errors_after) = old_http[key], new_http[key]
        if errors_after > errors_before:
            out.regressions.append(
                Change(key, float(errors_before), float(errors_after), "more failed requests (count, not ms)")
            )
            continue
        _judge(out, key, p95_before, p95_after, threshold, min_delta_ms)
    return out


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:,.1f}"


def render(result: Comparison) -> str:
    """A plain-text report of *result*."""
    lines: list[str] = []
    for title, changes in (("Regressions", result.regressions), ("Improvements", result.improvements)):
        if not changes:
            continue
        lines.append(f"{title}:")
        for change in changes:
            ratio = f" (x{change.ratio:.2f})" if change.ratio else ""
            note = f" {change.note}" if change.note else ""
            lines.append(f"  {change.key}: {_fmt(change.before)} -> {_fmt(change.after)} ms{ratio}{note}")
    lines.append(f"Unchanged: {result.unchanged}")
    if result.only_before:
        lines.append(f"Only in the first file: {', '.join(result.only_before)}")
    if result.only_after:
        lines.append(f"Only in the second file: {', '.join(result.only_after)}")
    lines.append("OK: no regression" if result.ok else f"FAILED: {len(result.regressions)} regression(s)")
    return "\n".join(lines)


def compare_files(before: Path, after: Path, *, threshold: float, min_delta_ms: float) -> Comparison:
    return compare(
        json.loads(before.read_text()),
        json.loads(after.read_text()),
        threshold=threshold,
        min_delta_ms=min_delta_ms,
    )
