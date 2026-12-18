"""Small helpers the runner and the concurrency run share: the percentile and the result file."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

KIND = "specivo-scale-bench"
VERSION = 2


def percentile(samples: list[float], q: float) -> float:
    """The nearest-rank *q*-th percentile (0 < q <= 100) of *samples* (not empty)."""
    if not samples:
        raise ValueError("no samples")
    ordered = sorted(samples)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)]


def write_result(path: Path, data: dict[str, Any], *, under: str | None = None) -> None:
    """Write *data* to the result file at *path*; with *under*, add it under that key of the file's data."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if under is not None:
        base = json.loads(path.read_text()) if path.exists() else {"kind": KIND, "version": VERSION}
        base[under] = data
        data = base
    path.write_text(json.dumps(data, indent=1, default=str))
