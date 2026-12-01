"""A cascade move's history names the issue it followed only to readers who may see that issue.

The predecessor is a private issue, or one in a project the reader has no
access to. The moved issue's history is read through the issue page, the REST
API and the MCP tool: a reader who may not see the predecessor finds neither
its key nor its title anywhere, only "follows a preceding issue"; a reader who
may see it gets the key. Non-admin readers: an administrator sees everything.
Serial: the MCP tool runs on the server's own entry point.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.comments import specivo_list_comments
from specivo.models.issue import Issue
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from specivo.services.scheduling_planner import Change, Mode
from specivo.services.scheduling_service import SchedulingService
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_EDITING = ["view_issues", "edit_issues", "manage_issue_relations"]
_SECRET_TITLE = "Quiet harbour plan"
_FOREIGN_TITLE = "Lantern supplier audit"


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every MCP tool call on the test's rolled-back session."""

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@dataclass
class Scene:
    world: World
    alex: User  # moved everything; sees both predecessors
    priya: User  # sees the moved issues only
    secret: Issue  # private predecessor in the home project, assigned to Alex
    foreign: Issue  # predecessor in the project Priya has no access to
    after_secret: Issue
    after_foreign: Issue


async def _create(db: AsyncSession, world: World, project, subject: str, start: date, due: date, **kw) -> Issue:
    created = await IssueService().create(
        db,
        project,
        IssueCreate(
            project_key=project.key,
            tracker_id=world.tracker_id,
            subject=subject,
            start_date=start,
            due_date=due,
            **kw,
        ),
        world.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


@pytest.fixture
async def scene(db_session: AsyncSession) -> Scene:
    db = db_session
    world = await build_world(db, "SHV")
    alex = UserFactory.build(login="shv_alex", status="active")
    priya = UserFactory.build(login="shv_priya", status="active")
    db.add_all([alex, priya])
    await db.commit()
    await grant(db, alex, world.home, _EDITING)
    await grant(db, alex, world.hidden, _EDITING)
    await grant(db, priya, world.home, ["view_issues"])
    secret = await _create(db, world, world.home, _SECRET_TITLE, date(2026, 12, 1), date(2026, 12, 5), is_private=True)
    secret.assigned_to_id = alex.id
    foreign = await _create(db, world, world.hidden, _FOREIGN_TITLE, date(2026, 12, 1), date(2026, 12, 5))
    after_secret = await _create(db, world, world.home, "Paint the hull", date(2026, 12, 6), date(2026, 12, 8))
    after_foreign = await _create(db, world, world.home, "Fit the lamps", date(2026, 12, 6), date(2026, 12, 8))
    db.add_all(
        [
            IssueRelation(issue_from_id=secret.id, issue_to_id=after_secret.id, relation_type="precedes", delay=2),
            IssueRelation(issue_from_id=foreign.id, issue_to_id=after_foreign.id, relation_type="precedes", delay=0),
        ]
    )
    await db.commit()
    scheduling = SchedulingService()
    for predecessor in (secret, foreign):
        changes = [Change(predecessor.id, due=date(2026, 12, 9))]
        plan = await scheduling.plan(db, alex, changes)
        assert [m.issue_id for m in plan.moves][1:] in ([after_secret.id], [after_foreign.id])
        await scheduling.apply(db, alex, changes, Mode.PUSH, plan.plan_token)
        await db.commit()
    return Scene(world, alex, priya, secret, foreign, after_secret, after_foreign)


async def _raw_key(db: AsyncSession, user: User) -> str:
    _key, raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    await db.commit()
    return raw


async def _read_history(client: AsyncClient, db: AsyncSession, reader: User, moved: Issue) -> dict[str, str]:
    """The moved issue's history as *reader* gets it from the web page, the REST API and the MCP tool."""
    token = _make_access_token(reader, get_settings())
    page = await client.get(f"/issue/{moved.display_key}/", cookies={"access_token": token})
    assert page.status_code == 200
    rest = await client.get(
        f"/api/v1/issues/{moved.display_key}/?include=journals", headers={"Authorization": f"Bearer {token}"}
    )
    assert rest.status_code == 200
    mcp_raw_key_var.set(await _raw_key(db, reader))
    mcp = await specivo_list_comments(issue_ref=moved.display_key, include_changes=True, limit=50)
    return {"web": page.text, "rest": rest.text, "mcp": mcp}


async def test_a_reader_who_may_not_see_the_predecessor_gets_no_key_and_no_title(
    use_test_session, client, db_session, scene
):
    for moved, hidden, title in (
        (scene.after_secret, scene.secret, _SECRET_TITLE),
        (scene.after_foreign, scene.foreign, _FOREIGN_TITLE),
    ):
        history = await _read_history(client, db_session, scene.priya, moved)
        for surface, body in history.items():
            assert hidden.display_key not in body, surface
            assert title not in body, surface
        assert "Rescheduled: follows a preceding issue" in history["web"]
        assert "rescheduled: follows a preceding issue" in history["mcp"]
        assert '"property":"schedule"' in history["rest"].replace(" ", "")


async def test_a_reader_who_may_see_the_predecessor_gets_its_key(use_test_session, client, db_session, scene):
    history = await _read_history(client, db_session, scene.alex, scene.after_secret)
    for surface, body in history.items():
        assert scene.secret.display_key in body, surface
    assert f"rescheduled: follows {scene.secret.display_key} (delay 2 days)" in history["mcp"]
    foreign = await _read_history(client, db_session, scene.alex, scene.after_foreign)
    assert all(scene.foreign.display_key in body for body in foreign.values())
