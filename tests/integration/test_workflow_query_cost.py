"""Query bounds for workflow checks on issue creation and status edits."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.workflow import WorkflowTransition
from specivo.services.workflow_service import WorkflowService, WorkflowWrite
from tests.factories.lookups import TrackerFactory
from tests.integration.on_behalf_workflow_world import WorkflowWorld, build_workflow_world, stored_seed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> WorkflowWorld:
    return await build_workflow_world(db_session, "WQC")


@pytest.mark.parametrize(("explicit", "bound"), [(False, 1), (True, 4)])
async def test_initial_status_query_bound(
    db_session: AsyncSession, world: WorkflowWorld, explicit: bool, bound: int, record_property
) -> None:
    service = WorkflowService()
    actor = world.user("mona")
    tracker = TrackerFactory.build(default_status_id=world.open.id)
    db_session.add(tracker)
    await db_session.flush()
    [role_id] = await service.role_ids(db_session, actor, world.project.id)
    db_session.add(
        WorkflowTransition(
            tracker_id=tracker.id, role_id=role_id, old_status_id=world.open.id, new_status_id=world.closed.id
        )
    )
    await db_session.flush()

    connection = (await db_session.connection()).sync_connection
    statements: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(connection, "before_cursor_execute", record)
    try:
        chosen = await service.initial_status(
            db_session, world.project.id, tracker.id, world.closed.id if explicit else None, {}, actor
        )
    finally:
        event.remove(connection, "before_cursor_execute", record)

    record_property("workflow_queries", len(statements))
    assert chosen == (world.closed.id if explicit else world.open.id)
    assert len(statements) <= bound, (len(statements), statements)
    if explicit:
        assert any("SELECT EXISTS" in sql and "FROM workflow_transitions" in sql for sql in statements)


async def test_transition_and_field_rules_resolve_roles_once(
    db_session: AsyncSession, world: WorkflowWorld, monkeypatch: pytest.MonkeyPatch, record_property
) -> None:
    service = WorkflowService()
    resolve = AsyncMock(wraps=service.role_ids)
    monkeypatch.setattr(service, "role_ids", resolve)
    seed = await stored_seed(db_session, world)
    await service.check_write(db_session, WorkflowWrite(seed, {}, world.closed.id), world.user("mona"))
    record_property("role_resolutions", resolve.await_count)
    assert resolve.await_count == 1
