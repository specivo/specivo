"""The rows the scenarios read: chosen once per run from the generated data, by SQL.

Everything here is looked up, not assumed: the largest project, a small
public one, the issue with the most inbound links (the hub), the epic and the
deepest node of the big tree, a wiki page with a history, the busiest agent
session of the largest project, and so on.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

#: An address the audit rows use (the documentation ranges only, never a real network).
AUDIT_IP = "198.51.100.7"

#: A public project of about median size.
SMALL_PROJECT_SQL = """
    SELECT key FROM projects WHERE is_public AND issue_sequence > 0
    ORDER BY issue_sequence, id OFFSET (SELECT count(*) / 2 FROM projects WHERE is_public AND issue_sequence > 0)
    LIMIT 1"""

#: Looked up with ``:project`` (the main project from the dataset's metadata) bound.
_LOOKUPS: dict[str, str] = {
    "small_project": SMALL_PROJECT_SQL.replace("SELECT key", "SELECT id", 1),
    "hub_issue": "SELECT target_issue_id FROM entity_links WHERE target_issue_id IS NOT NULL"
    " GROUP BY 1 ORDER BY count(*) DESC LIMIT 1",
    "epic": "SELECT id FROM issues WHERE project_id = :project AND sequence_number = :epic_sequence",
    "tree_root": "SELECT id FROM issues WHERE project_id = :project AND sequence_number = :tree_root_sequence",
    "suggested_issue": """
        SELECT source_issue_id FROM entity_suggestions s JOIN issues i ON i.id = s.source_issue_id
        WHERE i.project_id = :project AND NOT i.is_private GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1""",
    "wiki_page": """
        SELECT p.id FROM wiki_pages p JOIN wikis w ON w.id = p.wiki_id
        WHERE w.project_id = :project AND p.parent_id IS NOT NULL
        ORDER BY (SELECT count(*) FROM wiki_contents c WHERE c.page_id = p.id) DESC, p.id LIMIT 1""",
    "agent_issue": """
        SELECT a.issue_id FROM agent_work_session_issues a WHERE a.project_id = :project AND a.issue_id IS NOT NULL
        GROUP BY 1 ORDER BY sum(a.step_count) DESC, 1 LIMIT 1""",
    "agent_session_row": """
        SELECT s.id FROM agent_work_sessions s JOIN agent_work_session_issues a ON a.work_session_id = s.id
        WHERE a.project_id = :project AND s.id = s.root_id GROUP BY s.id ORDER BY max(s.step_count) DESC, s.id
        LIMIT 1""",
}
_LEAF = "SELECT id FROM issues WHERE root_id = :root AND rgt = lft + 1 ORDER BY lft {order} LIMIT 1"


def main_project(meta: dict[str, Any]) -> dict[str, int]:
    """The main (largest) project of the dataset: ``id``, ``epic_sequence``, ``tree_root_sequence``."""
    found = meta.get("main_project")
    if not found:
        raise SystemExit("the bench dataset predates the main project metadata: generate it again")
    return {str(k): int(v) for k, v in found.items()}


@dataclass(frozen=True, slots=True)
class Fixtures:
    anchor: date
    readers: dict[str, int]
    ids: dict[str, int]
    former_login: str
    #: The rightmost and the leftmost leaf of the big tree (an insert under the first shifts nearly all of it).
    tree_leaf: int
    tree_leaf_first: int
    wiki_slug: str

    def __getitem__(self, name: str) -> int:
        return self.ids[name]


async def load(conn: AsyncConnection, meta: dict[str, Any]) -> Fixtures:
    """Look up every fixture row; fails when the dataset lacks one."""
    if not meta.get("anchor"):
        raise SystemExit("the bench database holds no generated dataset: run `make bench-generate` first")
    main = main_project(meta)
    binds = {"project": main["id"], **main}
    ids: dict[str, int] = {"largest_project": main["id"]}
    for name, sql in _LOOKUPS.items():
        value = await conn.scalar(text(sql), binds)
        if value is None:
            raise SystemExit(f"the dataset has no row for fixture {name!r}: generate it again")
        ids[name] = int(value)
    last = await conn.scalar(text(_LEAF.format(order="DESC")), {"root": ids["tree_root"]})
    first = await conn.scalar(text(_LEAF.format(order="ASC")), {"root": ids["tree_root"]})
    slug = await conn.scalar(text("SELECT slug FROM wiki_pages WHERE id = :id"), {"id": ids["wiki_page"]})
    former = await conn.scalar(text("SELECT value ->> 'former_login' FROM bench_gen.meta WHERE key = 'renamed'"))
    return Fixtures(
        anchor=date.fromisoformat(meta["anchor"]),
        readers={str(k): int(v) for k, v in meta["readers"].items()},
        ids=ids,
        former_login=str(former or "user4000"),
        tree_leaf=int(last or ids["tree_root"]),
        tree_leaf_first=int(first or ids["tree_root"]),
        wiki_slug=str(slug),
    )
