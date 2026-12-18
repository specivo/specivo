"""Compare two result files of the scale benchmark and list what got slower.

Pure logic over the JSON the runner writes (no database).

- The two runs must be comparable: the same dataset (scale, seed, anchor day)
  and the same server settings. Otherwise the comparison fails unless
  ``force`` is set.
- A scenario regresses when its warm **median** (``p50_ms``) grew by more
  than the threshold *and* by more than the noise floor in milliseconds (a
  2 ms query that takes 3 ms is noise, not a +50% regression), or when it ran
  before and fails now. The median of the warm runs is steadier than their
  p95 over a handful of calls; the targets still apply to the p95.
- A scenario of the first run that the second lacks fails the comparison,
  unless the second run was a declared subset (``--only`` or ``--readers``).
- Concurrency endpoints are compared on their p95 (many samples) and on their
  error *rate*: a rate up by more than ``ERROR_RATE_FLOOR`` is a regression.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Default allowed growth of a median (0.25 = 25%).
DEFAULT_THRESHOLD = 0.25
#: Default noise floor: a growth smaller than this many milliseconds is never a regression.
DEFAULT_MIN_DELTA_MS = 10.0
#: An HTTP error rate may grow by this much (0.005 = half a percent of the requests) before it counts.
ERROR_RATE_FLOOR = 0.005
#: What makes two runs comparable.
_DATASET_KEYS = ("scale", "seed", "anchor")


@dataclass(frozen=True, slots=True)
class Change:
    """One measurement in both files."""

    key: str
    before: float | None
    after: float | None
    note: str = ""
    unit: str = "ms"

    @property
    def ratio(self) -> float | None:
        if self.before is None or self.after is None or self.before <= 0:
            return None
        return self.after / self.before


@dataclass(slots=True)
class Comparison:
    """The outcome of a comparison: regressions, missing scenarios and an incomparable pair fail it."""

    regressions: list[Change] = field(default_factory=list)
    improvements: list[Change] = field(default_factory=list)
    unchanged: int = 0
    only_before: list[str] = field(default_factory=list)
    only_after: list[str] = field(default_factory=list)
    #: True when the second run left scenarios out on purpose (``--only`` / ``--readers``).
    subset: bool = False
    #: Why the two runs are not comparable (empty: they are, or ``force`` was set).
    mismatches: list[str] = field(default_factory=list)

    @property
    def missing(self) -> list[str]:
        """Scenarios of the first run the second lacks without having declared a subset."""
        return [] if self.subset else self.only_before

    @property
    def ok(self) -> bool:
        return not self.regressions and not self.missing and not self.mismatches


def scenario_key(row: dict[str, Any]) -> str:
    return f"{row['name']} [{row['reader']}]"


def _differences(label: str, old: dict[str, Any], new: dict[str, Any], keys: Any) -> list[str]:
    return [f"{label} {key}: {old.get(key)} vs {new.get(key)}" for key in keys if old.get(key) != new.get(key)]


def _settings(result: dict[str, Any]) -> dict[str, Any]:
    return (result.get("database") or {}).get("settings") or {}


def mismatches(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What differs between the runs' datasets and server settings (empty when they are comparable)."""
    old_settings, new_settings = _settings(before), _settings(after)
    return _differences(
        "dataset", before.get("dataset") or {}, after.get("dataset") or {}, _DATASET_KEYS
    ) + _differences("setting", old_settings, new_settings, sorted(set(old_settings) | set(new_settings)))


def _declared_subset(result: dict[str, Any]) -> bool:
    options = result.get("options") or {}
    return bool(options.get("only") or options.get("readers"))


def _scenario_medians(result: dict[str, Any]) -> dict[str, tuple[float | None, str | None]]:
    """``key -> (warm median in ms, error)`` of every scenario row in *result*."""
    return {scenario_key(row): (row.get("p50_ms"), row.get("error")) for row in result.get("scenarios", [])}


def _concurrency(result: dict[str, Any]) -> dict[str, tuple[float | None, float]]:
    """``endpoint -> (p95 in ms, error rate)`` of the concurrency run in *result*, if it has one."""
    run = result.get("concurrency") or {}
    found: dict[str, tuple[float | None, float]] = {}
    for name, stats in (run.get("endpoints") or {}).items():
        requests = int(stats.get("requests", 0))
        errors = int(stats.get("errors", 0))
        found[f"http {name}"] = (stats.get("p95_ms"), errors / requests if requests else 0.0)
    return found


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


def _compare_http(
    out: Comparison, before: dict[str, Any], after: dict[str, Any], threshold: float, floor: float
) -> None:
    old_http, new_http = _concurrency(before), _concurrency(after)
    for key in sorted(set(old_http) & set(new_http)):
        (p95_before, rate_before), (p95_after, rate_after) = old_http[key], new_http[key]
        if rate_after > rate_before + ERROR_RATE_FLOOR:
            out.regressions.append(
                Change(key, rate_before * 100, rate_after * 100, "higher error rate", unit="% of requests")
            )
            continue
        _judge(out, key, p95_before, p95_after, threshold, floor)


def compare(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    min_delta_ms: float = DEFAULT_MIN_DELTA_MS,
    force: bool = False,
) -> Comparison:
    """Compare result *after* with result *before*."""
    out = Comparison(subset=_declared_subset(after))
    if not force:
        out.mismatches = mismatches(before, after)
    old, new = _scenario_medians(before), _scenario_medians(after)
    out.only_before = sorted(set(old) - set(new))
    out.only_after = sorted(set(new) - set(old))
    for key in sorted(set(old) & set(new)):
        (median_before, error_before), (median_after, error_after) = old[key], new[key]
        if error_after and not error_before:
            out.regressions.append(Change(key, median_before, None, f"fails now: {error_after}"))
            continue
        _judge(out, key, median_before, median_after, threshold, min_delta_ms)
    _compare_http(out, before, after, threshold, min_delta_ms)
    return out


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:,.1f}"


def _change_lines(title: str, changes: list[Change]) -> list[str]:
    if not changes:
        return []
    lines = [f"{title}:"]
    for change in changes:
        ratio = f" (x{change.ratio:.2f})" if change.ratio else ""
        note = f" {change.note}" if change.note else ""
        lines.append(f"  {change.key}: {_fmt(change.before)} -> {_fmt(change.after)} {change.unit}{ratio}{note}")
    return lines


def _verdict(result: Comparison) -> str:
    if result.ok:
        return "OK: no regression"
    problems = len(result.regressions) + len(result.missing) + (1 if result.mismatches else 0)
    return f"FAILED: {len(result.regressions)} regression(s), {problems} problem(s) in all"


def render(result: Comparison) -> str:
    """A plain-text report of *result*."""
    lines: list[str] = []
    if result.mismatches:
        lines.append("Not comparable (pass --force to compare anyway):")
        lines += [f"  {m}" for m in result.mismatches]
    lines += _change_lines("Regressions", result.regressions)
    lines += _change_lines("Improvements", result.improvements)
    lines.append(f"Unchanged: {result.unchanged}")
    if result.only_before:
        label = "Left out of the second run (a declared subset)" if result.subset else "Missing from the second run"
        lines.append(f"{label}: {', '.join(result.only_before)}")
    if result.only_after:
        lines.append(f"Only in the second file: {', '.join(result.only_after)}")
    lines.append(_verdict(result))
    return "\n".join(lines)


def compare_files(
    before: Path, after: Path, *, threshold: float, min_delta_ms: float, force: bool = False
) -> Comparison:
    return compare(
        json.loads(before.read_text()),
        json.loads(after.read_text()),
        threshold=threshold,
        min_delta_ms=min_delta_ms,
        force=force,
    )
