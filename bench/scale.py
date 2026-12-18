"""Dataset sizes of the scale benchmark: row counts per scale and the disk they need.

Pure arithmetic, no database. ``full`` is the baseline of the Benchmark Plan (a
large instance: 5M issues); ``1/10`` and ``1/100`` are fractions of it, and any
other fraction can be asked for (``--scale 0.002``). The population tables
(projects, people, roles) keep their full size at every scale, as the plan's
measurements did: the reader shapes (a member of 125 projects, 300 public
projects) only hold with all of them.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from fractions import Fraction

#: Named scales and their fraction of the baseline.
NAMED_SCALES: dict[str, Fraction] = {
    "1/100": Fraction(1, 100),
    "1/10": Fraction(1, 10),
    "full": Fraction(1, 1),
}

#: Rows of the scaled tables at the baseline (``full``).
BASELINE: dict[str, int] = {
    "issues": 5_000_000,
    "journals": 50_000_000,
    "comments": 20_000_000,
    "journal_details": 30_000_000,
    "wiki_pages": 500_000,
    "wiki_versions": 5_000_000,
    "search_chunks": 30_000_000,
    "entity_links": 20_000_000,
    "audit_rows": 200_000_000,
    "ai_usage_entries": 50_000_000,
}

#: Bytes per row, heap plus indexes, measured on the 1/10 run of the review (December 2026).
BYTES_PER_ROW: dict[str, int] = {
    "issues": 3_100,
    "journals": 235,
    "journal_details": 115,
    "wiki_versions": 3_100,
    "search_chunks": 760,
    "chunk_embeddings": 2_000,
    "entity_vectors": 2_000,
    "entity_links": 490,
    "audit_rows": 375,
    "ai_usage_entries": 520,
}

#: Fixed population: the same at every scale.
PROJECTS = 500
PEOPLE = 5_000
SERVICE_ACCOUNTS = 200
ADMINS = 5
BROAD_MEMBERS = 20
BROAD_PROJECTS = 125
CUSTOM_ROLES = 14
GROUPS = 6
#: Months of audit rows and AI usage entries.
MONTHS = 12

#: WAL the bench server keeps (``max_wal_size``) plus room for sorts and index builds, as a share of the data.
_OVERHEAD_SHARE = 0.25
_WAL_BYTES = 1 << 30


def parse_scale(value: str) -> Fraction:
    """The fraction of the baseline *value* names: ``1/100``, ``1/10``, ``full``, or a number in (0, 1]."""
    if value in NAMED_SCALES:
        return NAMED_SCALES[value]
    try:
        fraction = Fraction(value).limit_denominator(1_000_000)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"not a scale: {value!r} (use 1/100, 1/10, full or a fraction such as 0.002)") from exc
    if not 0 < fraction <= 1:
        raise ValueError(f"a scale must be above 0 and at most 1, not {value!r}")
    return fraction


@dataclass(frozen=True, slots=True)
class Sizes:
    """Row counts of one generated dataset."""

    scale: str
    projects: int
    people: int
    service_accounts: int
    admins: int
    issues: int
    journals: int
    comments: int
    journal_details: int
    wiki_pages: int
    wiki_versions: int
    search_chunks: int
    entity_links: int
    audit_rows: int
    ai_usage_entries: int
    #: The largest parent tree (sub-tasks under one root) and the largest epic (direct children).
    tree_nodes: int
    epic_children: int

    def as_dict(self) -> dict[str, int | str]:
        return asdict(self)


def _scaled(name: str, fraction: Fraction, minimum: int) -> int:
    return max(minimum, math.ceil(BASELINE[name] * fraction))


def sizes_for(fraction: Fraction) -> Sizes:
    """The row counts at *fraction* of the baseline (each at least a small floor, so tiny scales still work)."""
    issues = _scaled("issues", fraction, 2_000)
    wiki_pages = _scaled("wiki_pages", fraction, 200)
    return Sizes(
        scale=str(fraction),
        projects=PROJECTS,
        people=PEOPLE,
        service_accounts=SERVICE_ACCOUNTS,
        admins=ADMINS,
        issues=issues,
        journals=max(issues * 2, _scaled("journals", fraction, 0)),
        comments=max(issues, _scaled("comments", fraction, 0)),
        journal_details=_scaled("journal_details", fraction, 1_000),
        wiki_pages=wiki_pages,
        wiki_versions=max(wiki_pages, _scaled("wiki_versions", fraction, 0)),
        search_chunks=_scaled("search_chunks", fraction, 5_000),
        entity_links=_scaled("entity_links", fraction, 5_000),
        audit_rows=_scaled("audit_rows", fraction, 20_000),
        ai_usage_entries=_scaled("ai_usage_entries", fraction, 5_000),
        # The plan's 1k-node trees and 20k-child epics, cut to what the scale's issues can hold.
        tree_nodes=min(1_000, issues // 20),
        epic_children=min(20_000, issues // 25),
    )


def estimate_bytes(sizes: Sizes) -> dict[str, int]:
    """Disk the dataset needs, per table group and in total (``total``, with WAL and build room)."""
    rows = {
        "issues": sizes.issues,
        "journals": sizes.journals,
        "journal_details": sizes.journal_details,
        "wiki_versions": sizes.wiki_versions,
        "search_chunks": sizes.search_chunks,
        "chunk_embeddings": sizes.search_chunks,
        "entity_vectors": sizes.issues + sizes.wiki_pages,
        "entity_links": sizes.entity_links,
        "audit_rows": sizes.audit_rows,
        "ai_usage_entries": sizes.ai_usage_entries,
    }
    parts = {name: count * BYTES_PER_ROW[name] for name, count in rows.items()}
    data = sum(parts.values())
    parts["data"] = data
    parts["total"] = int(data * (1 + _OVERHEAD_SHARE)) + _WAL_BYTES
    return parts


def human_bytes(count: int) -> str:
    """*count* bytes as ``1.2 GB`` (powers of 1024)."""
    size = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"
