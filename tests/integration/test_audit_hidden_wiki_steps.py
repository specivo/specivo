"""Agent session steps leave out rows naming a wiki page of a project whose wiki the reader may not read.

Typed link and link suggestion rows store both ends' refs (``ref``,
``other_ref``); a page end is ``wiki:KEY/slug``. ``hidden_steps_clause``
filters them at read time, so rows written before the rule are covered.
Positive control: the administrator, who reads both wikis, keeps every row.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.security_audit import SecurityAuditLog
from specivo.services.agent_work_session_reads import hidden_steps_clause
from specivo.services.security_audit_service import AuditEvent, bounded_log
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.link_graph_helpers import build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _kept(db: AsyncSession, viewer, ids: dict[str, int]) -> set[str]:
    clause = await hidden_steps_clause(db, viewer)
    stmt = select(SecurityAuditLog.id).where(SecurityAuditLog.id.in_(ids.values()))
    if clause is not None:
        stmt = stmt.where(clause)
    found = set((await db.execute(only_own_audit_rows(stmt))).scalars())
    return {name for name, row_id in ids.items() if row_id in found}


async def test_rows_naming_a_page_of_a_wiki_the_reader_may_not_read_are_left_out(db_session: AsyncSession) -> None:
    world = await build_world(db_session, "AHW")
    shapes = {
        "hidden_page": {"ref": "AHWH-1", "other_ref": f"wiki:{world.hidden.key}/payroll-plan"},
        "hidden_page_lower_case": {"ref": f"Wiki:{world.hidden.key.lower()}/payroll-plan", "other_ref": "AHWH-1"},
        "own_page": {"ref": "AHWH-1", "other_ref": f"wiki:{world.home.key}/team-notes"},
        "unknown_project": {"ref": "AHWH-1", "other_ref": "wiki:NOSUCHPROJECT/page"},
        "no_page": {"ref": "AHWH-1", "other_ref": "AHWH-2"},
    }
    rows = {
        name: bounded_log(
            {
                "event_type": str(AuditEvent.TYPED_LINK_ADDED),
                "project_id": world.home.id,
                "details": {"tool": "link", "source": "mcp", "edge": "link:1", "link_type": "see_also", **details},
            }
        )
        for name, details in shapes.items()
    }
    db_session.add_all(rows.values())
    await db_session.flush()
    ids = {name: row.id for name, row in rows.items()}

    assert await _kept(db_session, world.reader, ids) == {"own_page", "unknown_project", "no_page"}
    assert await _kept(db_session, world.admin, ids) == set(shapes)
