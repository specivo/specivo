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
from specivo.services.entity_link_refs import canonical_ref
from specivo.services.entity_link_types import parse_item_ref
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


def _row(event: AuditEvent, details: dict, project_id: int | None = None):
    return bounded_log(
        {"event_type": str(event), "project_id": project_id, "details": {"tool": "t", "source": "mcp", **details}}
    )


async def test_a_renamed_project_keeps_its_old_wiki_refs_hidden(db_session: AsyncSession) -> None:
    from specivo.models.project import ProjectKeyAlias

    world = await build_world(db_session, "AHR")
    old_key = world.hidden.key
    row = _row(
        AuditEvent.TYPED_LINK_ADDED, {"ref": "AHRH-1", "other_ref": f"wiki:{old_key}/payroll-plan"}, world.home.id
    )
    db_session.add(row)
    await db_session.flush()
    world.hidden.key = "AHRZ"
    db_session.add(ProjectKeyAlias(old_key=old_key, project_id=world.hidden.id, renamed_by_id=world.admin.id))
    await db_session.flush()

    assert await _kept(db_session, world.reader, {"old_ref": row.id}) == set()
    assert await _kept(db_session, world.admin, {"old_ref": row.id}) == {"old_ref"}


async def test_wiki_event_rows_of_an_unreadable_wiki_are_left_out(db_session: AsyncSession) -> None:
    from tests.integration.link_graph_helpers import grant

    world = await build_world(db_session, "AHE")
    # The reader manages the hidden project but may not read its wiki.
    await grant(db_session, world.reader, world.hidden, ["manage_project", "view_issues"])
    page = {"slug": "payroll-plan", "title": "Payroll plan"}
    rows = {
        "hidden_by_key": _row(AuditEvent.WIKI_READ, {"project_key": f" {world.hidden.key.lower()} ", **page}),
        "hidden_by_project": _row(AuditEvent.WIKI_UPDATED, page, world.hidden.id),
        "own_wiki": _row(AuditEvent.WIKI_READ, {"project_key": world.home.key, **page}, world.home.id),
        # Not a wiki event: a project key in its details names no page.
        "other_event": _row(AuditEvent.ISSUE_LISTED, {"project_key": world.hidden.key, "slug": "x"}, world.hidden.id),
    }
    db_session.add_all(rows.values())
    await db_session.flush()
    ids = {name: row.id for name, row in rows.items()}

    assert await _kept(db_session, world.reader, ids) == {"own_wiki", "other_event"}
    assert await _kept(db_session, world.admin, ids) == set(rows)


@pytest.mark.parametrize(
    "spelling",
    [
        " wiki:{key}/payroll-plan",
        "wiki : {key} / payroll-plan",
        "\twiki:\t{lower}/payroll-plan",
        "WIKI: {key}/payroll-plan",
        "\u00a0wiki\u00a0:\u3000{key}\u2009/payroll-plan",
    ],
)
async def test_a_ref_spelled_with_the_space_the_ref_grammar_accepts_is_left_out(
    db_session: AsyncSession, spelling: str
) -> None:
    world = await build_world(db_session, "AHS")
    ref = spelling.format(key=world.hidden.key, lower=world.hidden.key.lower())
    # The filter reads what the ref grammar reads: the same project.
    assert parse_item_ref(ref).project_key == world.hidden.key
    row = _row(AuditEvent.TYPED_LINK_ADDED, {"ref": "AHSH-1", "other_ref": ref}, world.home.id)
    db_session.add(row)
    await db_session.flush()

    assert await _kept(db_session, world.reader, {"spaced": row.id}) == set()
    assert await _kept(db_session, world.admin, {"spaced": row.id}) == {"spaced"}


async def test_page_rows_of_other_events_are_left_out(db_session: AsyncSession) -> None:
    world = await build_world(db_session, "AHO")
    hidden, home = world.hidden.key, world.home.key
    route = "/api/v1/projects/{project_key}/wiki/{slug}/"

    def request(key: str, project_id: int | None = None):
        params = {"project_key": f" {key.lower()}", "slug": "payroll-plan"}
        return _row(
            AuditEvent.API_REQUEST, {"method": "PUT", "route": route, "status": 200, "params": params}, project_id
        )

    rows = {
        "hidden_request": request(hidden),
        "hidden_request_by_project": request(home, world.hidden.id),
        "own_request": request(home, world.home.id),
        "hidden_issue_request": _row(
            AuditEvent.API_REQUEST,
            {"route": "/api/v1/projects/{project_key}/issues/", "params": {"project_key": hidden}},
        ),
        "hidden_wiki_list": _row(
            AuditEvent.API_REQUEST,
            {"route": "/api/v1/projects/{project_key}/wiki", "params": {"project_key": hidden}},
        ),
        "hidden_page_attachment": _row(
            AuditEvent.ATTACHMENT_UPLOADED,
            {"filename": "pay.pdf", "container_type": "WikiPage", "container_id": 7},
            world.hidden.id,
        ),
        "hidden_issue_attachment": _row(
            AuditEvent.ATTACHMENT_UPLOADED,
            {"filename": "pay.pdf", "container_type": "Issue", "container_id": 7},
            world.hidden.id,
        ),
        "hidden_page_tag": _row(AuditEvent.TAG_ADDED, {"name": "pay", "wiki_slug": "payroll-plan"}, world.hidden.id),
        "own_page_tag": _row(AuditEvent.TAG_ADDED, {"name": "pay", "wiki_slug": "team-notes"}, world.home.id),
        "hidden_issue_tag": _row(AuditEvent.TAG_ADDED, {"name": "pay", "target_ref": f"{hidden}-1"}, world.hidden.id),
        "hidden_page_by_id": _row(
            AuditEvent.TYPED_LINK_REMOVED,
            {"links": [{"id": 1, "kind": "wiki_page", "target_id": 7, "project_id": world.hidden.id}]},
            world.home.id,
        ),
        "own_page_by_id": _row(
            AuditEvent.TYPED_LINK_REMOVED,
            {"links": [{"id": 2, "kind": "wiki_page", "target_id": 8, "project_id": world.home.id}]},
            world.home.id,
        ),
    }
    db_session.add_all(rows.values())
    await db_session.flush()
    ids = {name: row.id for name, row in rows.items()}

    assert await _kept(db_session, world.reader, ids) == {
        "own_request",
        "hidden_issue_request",
        "own_page_tag",
        "hidden_issue_tag",
        "own_page_by_id",
        "hidden_issue_attachment",
    }
    assert await _kept(db_session, world.admin, ids) == set(rows)


async def test_get_links_logs_the_canonical_ref_and_the_pages_project(db_session: AsyncSession) -> None:
    from specivo.mcp.tools.links import _get_links
    from tests.integration.link_graph_helpers import page

    world = await build_world(db_session, "AHL")
    notes = await page(db_session, world, world.home, "Team notes")
    spelled = f"  wiki:{world.home.key.lower()}/{notes.slug} "
    await _get_links(db_session, world.admin, spelled)

    [row] = (
        await db_session.execute(
            only_own_audit_rows(select(SecurityAuditLog).where(SecurityAuditLog.details["tool"].astext == "get_links"))
        )
    ).scalars()
    assert row.details["ref"] == f"wiki:{world.home.key}/{notes.slug}"
    assert row.project_id == world.home.id


@pytest.mark.asyncio(loop_scope="function")
async def test_canonical_ref_formats_what_the_grammar_reads() -> None:
    assert canonical_ref(" wiki : acme / release-process ") == "wiki:ACME/release-process"
    assert canonical_ref(" issue: acme-12") == "ACME-12"
    assert canonical_ref(" tag:ACME/x ") == "tag:ACME/x"  # a hub ref is kept as written, trimmed


async def test_a_path_row_across_projects_names_no_project(db_session: AsyncSession) -> None:
    """A path names both ends: filed under the root's project only when the other end is in it too."""
    from specivo.mcp.tools.links import _get_links
    from specivo.services.agent_session_service import PROJECT_FREE_TOOLS
    from specivo.services.security_audit_service import project_rows_clause
    from tests.integration.link_graph_helpers import page

    world = await build_world(db_session, "AHP")
    notes = await page(db_session, world, world.home, "Team notes")
    plan = await page(db_session, world, world.home, "Plan")
    payroll = await page(db_session, world, world.hidden, "Payroll plan")
    await _get_links(
        db_session, world.admin, f"wiki:{world.home.key}/{notes.slug}", to=f"wiki:{world.home.key}/{plan.slug}"
    )
    await _get_links(
        db_session, world.admin, f"wiki:{world.home.key}/{notes.slug}", to=f"wiki:{world.hidden.key}/{payroll.slug}"
    )
    rows = select(SecurityAuditLog.details["to"].astext, SecurityAuditLog.project_id).where(
        SecurityAuditLog.details["tool"].astext == "get_links"
    )

    written = dict((await db_session.execute(only_own_audit_rows(rows))).all())
    assert written == {
        f"wiki:{world.home.key}/{plan.slug}": world.home.id,
        f"wiki:{world.hidden.key}/{payroll.slug}": None,
    }
    # The root project's readers (its agent session steps) see the same-project path only.
    shown = only_own_audit_rows(rows.where(project_rows_clause(world.home.id, PROJECT_FREE_TOOLS, None)))
    assert [to for to, _ in (await db_session.execute(shown)).all()] == [f"wiki:{world.home.key}/{plan.slug}"]
