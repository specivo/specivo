"""Workflow rules on every write path (world: ``on_behalf_workflow_world``).

- A new issue is a transition from its tracker's default status, and the
  required field rules of the status it is created in apply; read-only rules
  do not bind its first values.
- A move is judged as an edit that clears the version, the sprint, the
  category (and an assignee who may not be assigned in the target).
- Both validators resolve roles as ``permission_service`` does (the Non member
  role on a public project) and fail closed without one; an administrator
  bypasses only where ``admin_reaches``.
- Sprint completion and the parent roll-up are outside field rules; a
  recurring pattern's template status is judged at save time and again at generation.

In the world, ``Reporter`` (``rita``) has no transition and, in ``Open``, a
read-only target version and a required estimate; ``Manager`` (``mona``) may
go from ``Open`` to ``Closed``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.role import Role, RoleBuiltin
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.sprint import Sprint
from specivo.models.workflow import WorkflowFieldRule, WorkflowTransition
from specivo.schemas.issue import IssueCreate, IssueUpdate
from specivo.schemas.recurring_pattern import RecurringPatternCreate, RecurringPatternUpdate
from specivo.schemas.workflow import TransitionCreate
from specivo.services import acting_principal
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.services.sprint_service import SprintService
from specivo.services.workflow_service import WorkflowService, WorkflowWrite
from tests.factories.lookups import TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.integration.on_behalf_workflow_world import (
    REFUSED,
    WorkflowWorld,
    build_workflow_world,
    refusals,
    stored_seed,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_ISSUES = IssueService()


@pytest.fixture
async def world(db_session: AsyncSession) -> WorkflowWorld:
    return await build_workflow_world(db_session, "WEW")


@pytest.fixture
async def target(db_session: AsyncSession, world: WorkflowWorld) -> Project:
    """A second project where everyone of the world may add issues (the moves' target)."""
    db = db_session
    project = ProjectFactory.build(key="WEWT", identifier="wew-target", is_public=False)
    role = Role(name="WEW Target Adder", permissions=["view_issues", "add_issues", "edit_issues"], builtin=0)
    db.add_all([project, role])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    for name in ("rita", "mona", "for_rita", "for_mona"):
        member = Member(user_id=world.user(name).id, project_id=project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return project


async def _send(client: AsyncClient, w: WorkflowWorld, who: str, method: str, url: str, body: Any) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    return await client.request(method, f"/api/v1{url}", json=body, headers={"Authorization": f"Bearer {token}"})


async def _create(client: AsyncClient, w: WorkflowWorld, who: str, **fields: Any) -> Response:
    body = {"project_key": w.project.key, "tracker_id": w.tracker.id, "subject": "New work", **fields}
    return await _send(client, w, who, "POST", f"/projects/{w.project.key}/issues/", body)


def _error_code(resp: Response) -> str:
    return str(resp.json()["errors"][0]["code"])


async def _issue_count(db: AsyncSession, w: WorkflowWorld) -> int:
    return len((await db.scalars(select(Issue.id).where(Issue.project_id == w.project.id))).all())


# ---------------------------------------------------------------------------
# A new issue
# ---------------------------------------------------------------------------


async def test_empty_workflow_allows_tracker_change_with_the_same_status(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    await db_session.execute(delete(WorkflowTransition))
    destination = TrackerFactory.build(name="Unconfigured tracker", default_status_id=world.open.id)
    db_session.add(destination)
    await db_session.flush()
    seed = await stored_seed(db_session, world)
    data = {"tracker_id": destination.id, "lock_version": seed.lock_version}

    response = await _send(client, world, "mona", "PATCH", f"/issues/{world.seed_key}/", data)

    assert response.status_code == 200, response.text
    assert response.json()["tracker"]["id"] == destination.id
    assert response.json()["status"]["id"] == world.open.id


async def test_empty_transition_table_allows_tracker_change_for_actor_without_roles(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    await db_session.execute(delete(WorkflowTransition))
    await db_session.execute(delete(WorkflowFieldRule))
    outsider = UserFactory.build(login="wew_no_project_role", status="active")
    destination = TrackerFactory.build(name="Unconfigured tracker", default_status_id=world.open.id)
    db_session.add_all([outsider, destination])
    await db_session.flush()
    seed = await stored_seed(db_session, world)
    workflow = WorkflowService()
    assert await workflow.role_ids(db_session, outsider, seed.project_id) == []
    data = IssueUpdate(tracker_id=destination.id, lock_version=seed.lock_version)

    await workflow.check_write(db_session, WorkflowWrite(seed, data, seed.status_id), outsider)


async def test_empty_workflow_allows_explicit_start_for_tracker_without_default(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    await db_session.execute(delete(WorkflowTransition))
    tracker = TrackerFactory.build()
    db_session.add(tracker)
    await db_session.flush()

    response = await _create(client, world, "mona", tracker_id=tracker.id, status_id=world.open.id)

    assert response.status_code == 201, response.text
    assert response.json()["status"]["id"] == world.open.id


@pytest.mark.parametrize("change_status", [False, True])
async def test_tracker_edit_requires_the_destination_transition(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, change_status: bool
) -> None:
    w = world
    destination = TrackerFactory.build(name="Destination tracker", default_status_id=w.open.id)
    db_session.add(destination)
    await db_session.flush()
    seed = await stored_seed(db_session, w)
    target_status = w.closed if change_status else w.open
    data = {"tracker_id": destination.id, "status_id": target_status.id, "lock_version": seed.lock_version}

    denied = await _send(client, w, "mona", "PATCH", f"/issues/{w.seed_key}/", data)

    assert denied.status_code == 422, denied.text
    assert _error_code(denied) == "workflow_transition_denied"
    assert destination.name in denied.text and target_status.name in denied.text
    assert (await stored_seed(db_session, w)).tracker_id == w.tracker.id


async def test_tracker_edit_in_bulk_checks_the_destination_transition(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    destination = TrackerFactory.build(name="Bulk destination", default_status_id=w.open.id)
    db_session.add(destination)
    await db_session.flush()
    data = {"issue_ids": [w.seed_id], "updates": {"tracker_id": destination.id}}

    result = await _send(client, w, "mona", "POST", "/issues/bulk-update/", data)

    assert result.status_code == 200, result.text
    assert result.json()["succeeded"] == []
    [failed] = result.json()["failed"]
    assert failed["error"]["code"] == "workflow_transition_denied"
    assert destination.name in failed["error"]["message"]
    assert (await stored_seed(db_session, w)).tracker_id == w.tracker.id


@pytest.mark.parametrize("who", ["rita", "ada"])
async def test_tracker_edit_accepts_the_destination_transition_or_admin_bypass(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, who: str
) -> None:
    w = world
    destination = TrackerFactory.build(name="New tracker", default_status_id=w.open.id)
    db_session.add(destination)
    await db_session.flush()
    if who == "rita":
        [role_id] = await WorkflowService().role_ids(db_session, w.user(who), w.project.id)
        db_session.add(
            WorkflowTransition(
                tracker_id=destination.id, role_id=role_id, old_status_id=w.open.id, new_status_id=w.closed.id
            )
        )
        await db_session.flush()
    seed = await stored_seed(db_session, w)
    data = {"tracker_id": destination.id, "status_id": w.closed.id, "lock_version": seed.lock_version}

    allowed = await _send(client, w, who, "PATCH", f"/issues/{w.seed_key}/", data)

    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["tracker"]["id"] == destination.id
    assert allowed.json()["status"]["id"] == w.closed.id


async def test_create_in_a_status_the_creator_may_not_reach_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    before = await _issue_count(db_session, w)
    resp = await _create(client, w, "rita", status_id=w.closed.id, estimated_hours=2)
    assert resp.status_code == 422, resp.text
    assert _error_code(resp) == "workflow_transition_denied"
    assert await _issue_count(db_session, w) == before


@pytest.mark.parametrize("who", ["mona", "ada"])
async def test_create_through_an_allowed_transition_or_as_an_administrator(
    client: AsyncClient, world: WorkflowWorld, who: str
) -> None:
    w = world
    resp = await _create(client, w, who, status_id=w.closed.id, estimated_hours=2)
    assert resp.status_code == 201, resp.text
    assert resp.json()["status"]["id"] == w.closed.id


async def test_create_in_the_default_status_needs_no_transition_but_its_required_fields(
    client: AsyncClient, world: WorkflowWorld
) -> None:
    w = world
    missing = await _create(client, w, "rita", status_id=w.open.id)
    assert missing.status_code == 422, missing.text
    assert _error_code(missing) == "workflow_field_required"
    assert missing.json()["errors"][0]["field"] == "estimated_hours"
    # Zero hours reads as none.
    zero = await _create(client, w, "rita", estimated_hours=0)
    assert zero.status_code == 422, zero.text
    created = await _create(client, w, "rita", estimated_hours=2)
    assert created.status_code == 201, created.text
    assert created.json()["status"]["id"] == w.open.id


@pytest.mark.parametrize(
    ("who", "has_start", "expected"),
    [("mona", True, 201), ("mona", False, 422), ("rita", True, 422), ("for_rita", True, 403)],
)
async def test_explicit_creation_status_without_a_tracker_default(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, who: str, has_start: bool, expected: int
) -> None:
    tracker = TrackerFactory.build()
    db_session.add(tracker)
    await db_session.flush()
    if has_start:
        [role_id] = await WorkflowService().role_ids(db_session, world.user("mona"), world.project.id)
        db_session.add(
            WorkflowTransition(
                tracker_id=tracker.id, role_id=role_id, old_status_id=world.open.id, new_status_id=world.closed.id
            )
        )
        await db_session.flush()

    result = await _create(client, world, who, tracker_id=tracker.id, status_id=world.open.id)
    assert result.status_code == expected, result.text
    if expected == 201:
        assert result.json()["status"]["id"] == world.open.id
        incoming_only = await _create(client, world, who, tracker_id=tracker.id, status_id=world.closed.id)
        assert incoming_only.status_code == 422, incoming_only.text
        assert _error_code(incoming_only) == "workflow_transition_denied"
    else:
        assert _error_code(result) == (REFUSED if expected == 403 else "workflow_transition_denied")


async def test_a_read_only_rule_does_not_bind_a_new_issues_first_values(
    client: AsyncClient, world: WorkflowWorld
) -> None:
    w = world
    resp = await _create(client, w, "rita", estimated_hours=1, fixed_version_id=w.second.id)
    assert resp.status_code == 201, resp.text


async def test_an_agent_may_not_create_in_a_status_its_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    agent_id = w.user("for_rita").id
    resp = await _create(client, w, "for_rita", status_id=w.closed.id, estimated_hours=2)
    assert resp.status_code == 403, resp.text
    assert _error_code(resp) == REFUSED
    assert "allowed_status_ids" not in resp.text
    rows = await refusals(db_session, agent_id)
    assert rows and {r.permission for r in rows} == {"add_issues"}
    allowed = await _create(client, w, "for_mona", status_id=w.closed.id, estimated_hours=2)
    assert allowed.status_code == 201, allowed.text


async def test_an_agent_meets_its_persons_required_fields_on_create(client: AsyncClient, world: WorkflowWorld) -> None:
    w = world
    # The agent itself is a Manager (no field rule); its person is a Reporter (estimate required).
    resp = await _create(client, w, "for_rita")
    assert resp.status_code == 403, resp.text
    assert _error_code(resp) == REFUSED


async def test_a_tracker_edit_checks_required_and_readonly_rules_for_the_same_field(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    destination = TrackerFactory.build(name="Required date tracker", default_status_id=w.open.id)
    db_session.add(destination)
    await db_session.flush()
    [role] = await WorkflowService().role_ids(db_session, w.user("mona"), w.project.id)
    db_session.add(
        WorkflowTransition(tracker_id=destination.id, role_id=role, old_status_id=w.open.id, new_status_id=w.open.id)
    )
    for tracker_id, rule in [(w.tracker.id, "readonly"), (destination.id, "required")]:
        db_session.add(
            WorkflowFieldRule(
                tracker_id=tracker_id, role_id=role, status_id=w.open.id, field_name="due_date", rule=rule
            )
        )
    await db_session.flush()
    seed = await stored_seed(db_session, w)
    data = {"tracker_id": destination.id, "lock_version": seed.lock_version}
    url = f"/issues/{w.seed_key}/"

    missing = await _send(client, w, "mona", "PATCH", url, data)
    assert missing.status_code == 422, missing.text
    assert _error_code(missing) == "workflow_field_required"

    changed = await _send(client, w, "mona", "PATCH", url, {**data, "due_date": "2026-12-10"})
    assert changed.status_code == 422, changed.text
    assert _error_code(changed) == "workflow_field_readonly"
    assert (await stored_seed(db_session, w)).tracker_id == w.tracker.id


async def test_bulk_transition_refuses_a_missing_required_field(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    [role] = await WorkflowService().role_ids(db_session, w.user("mona"), w.project.id)
    db_session.add(
        WorkflowFieldRule(
            tracker_id=w.tracker.id, role_id=role, status_id=w.closed.id, field_name="due_date", rule="required"
        )
    )
    await db_session.flush()

    data = {"issue_ids": [w.seed_id], "updates": {"status_id": w.closed.id}}
    resp = await _send(client, w, "mona", "POST", "/issues/bulk-update/", data)

    assert resp.status_code == 200
    assert resp.json()["succeeded"] == []
    [failed] = resp.json()["failed"]
    assert failed["error"]["code"] == "workflow_field_required"
    assert (await stored_seed(db_session, w)).status_id == w.open.id


async def test_the_new_issue_form_starts_on_the_trackers_default_status(
    client: AsyncClient, world: WorkflowWorld
) -> None:
    w = world
    token = _make_access_token(w.user("rita"), get_settings())
    resp = await client.get(f"/projects/{w.project.key}/issues/new/", cookies={"access_token": token})
    assert resp.status_code == 200, resp.text
    assert "status_id: 0," in resp.text
    assert '<option value="0">-- Default --</option>' in resp.text


async def test_the_import_keeps_the_source_status(db_session: AsyncSession, world: WorkflowWorld) -> None:
    from specivo.importers.load.issue_loader import _IMPORT_CHECKS

    w = world
    data = IssueCreate(project_key=w.project.key, tracker_id=w.tracker.id, subject="Imported", status_id=w.closed.id)
    issue = await _ISSUES.create(db_session, w.project, data, w.user("rita"), checks=_IMPORT_CHECKS)
    assert issue.status_id == w.closed.id


# ---------------------------------------------------------------------------
# A recurring pattern's template status
# ---------------------------------------------------------------------------


def _pattern(w: WorkflowWorld, status_id: int | None) -> RecurringPatternCreate:
    return RecurringPatternCreate(
        name="Weekly check",
        template_tracker_id=w.tracker.id,
        template_status_id=status_id,
        template_subject="Check",
        template_estimated_hours=Decimal(1),
        freq="daily",
        dtstart=datetime(2026, 12, 1, 9, tzinfo=UTC),
    )


async def test_a_pattern_whose_template_status_the_author_may_not_create_in_is_refused(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    with pytest.raises(AppError) as refused:
        await RecurringPatternService().create(db_session, w.project, _pattern(w, w.closed.id), w.user("rita"))
    assert refused.value.code == "workflow_transition_denied"
    # The default status always passes.
    pattern = await RecurringPatternService().create(db_session, w.project, _pattern(w, None), w.user("rita"))
    assert pattern.template_status_id is None


@pytest.mark.parametrize(
    ("author", "restricted", "event_type"),
    [
        ("mona", "mona", "recurring_author_refused"),
        ("for_rita", "rita", "on_behalf_of_refused"),
    ],
)
async def test_a_revoked_template_transition_skips_due_occurrences(
    db_session: AsyncSession, world: WorkflowWorld, author: str, restricted: str, event_type: str
) -> None:
    w = world
    service = RecurringPatternService()
    workflow = WorkflowService()
    [role] = await workflow.role_ids(db_session, w.user(restricted), w.project.id)
    transition = dict(tracker_id=w.tracker.id, role_id=role, old_status_id=w.open.id, new_status_id=w.closed.id)
    if author != restricted:
        reporter = await db_session.get(Role, role)
        assert reporter is not None
        reporter.permissions = [*reporter.permissions, "manage_recurring_tasks"]
        db_session.add(WorkflowTransition(**transition))
    db_session.add(
        WorkflowTransition(tracker_id=w.tracker.id, role_id=role, old_status_id=w.closed.id, new_status_id=w.open.id)
    )
    await db_session.flush()
    clear_role_cache(db_session)
    actor = w.user(author)
    data = _pattern(w, w.closed.id).model_copy(update={"creation_lead_time_days": 1})
    with acting_principal.as_saved_account(actor, actor.works_for_id):
        pattern = await service.create(db_session, w.project, data, actor)
    await db_session.commit()

    await db_session.execute(delete(WorkflowTransition).filter_by(**transition))
    await db_session.commit()
    await workflow.invalidate_cache(w.tracker.id)
    now = datetime(2026, 12, 2, 10, tzinfo=UTC)

    assert await service.materialize(db_session, pattern, now) == []
    assert await service.materialize(db_session, pattern, now) == []
    skips = list(
        await db_session.scalars(
            select(RecurrenceException)
            .where(RecurrenceException.recurring_pattern_id == pattern.id)
            .order_by(RecurrenceException.occurrence_at)
        )
    )
    assert [(skip.occurrence_at.day, skip.reason, skip.missing_permission) for skip in skips] == [
        (1, "template_status_not_allowed", None),
        (2, "template_status_not_allowed", None),
    ]
    [audit] = list(
        await db_session.scalars(
            select(SecurityAuditLog).where(
                SecurityAuditLog.user_id == actor.id,
                SecurityAuditLog.resource_type == "recurring_pattern",
                SecurityAuditLog.resource_id == pattern.id,
                SecurityAuditLog.event_type == event_type,
            )
        )
    )
    assert audit.details["reason"] == "template_status_not_allowed"
    assert audit.permission is None
    if author != restricted:
        assert audit.details["on_behalf_of"] == w.user(restricted).id

    db_session.add(WorkflowTransition(**transition))
    await db_session.commit()
    await workflow.invalidate_cache(w.tracker.id)
    [created] = await service.materialize(db_session, pattern, now)
    assert created.original_occurrence_at == datetime(2026, 12, 3, 9, tzinfo=UTC)
    assert created.status_id == w.closed.id


# ---------------------------------------------------------------------------
# A move
# ---------------------------------------------------------------------------


async def _move(client: AsyncClient, w: WorkflowWorld, who: str, target: Project) -> Response:
    return await _send(client, w, who, "POST", f"/issues/{w.seed_key}/move/", {"target_project_key": target.key})


async def test_a_move_that_clears_a_read_only_version_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, target: Project
) -> None:
    w = world
    resp = await _move(client, w, "rita", target)
    assert resp.status_code == 422, resp.text
    assert _error_code(resp) == "workflow_field_readonly"
    seed = await stored_seed(db_session, w)
    assert (seed.project_id, seed.fixed_version_id) == (w.project.id, w.first.id)


async def test_a_move_by_someone_the_rule_does_not_bind_clears_the_version(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, target: Project
) -> None:
    w = world
    resp = await _move(client, w, "mona", target)
    assert resp.status_code == 200, resp.text
    seed = await stored_seed(db_session, w)
    assert (seed.project_id, seed.fixed_version_id) == (target.id, None)


async def test_an_agent_may_not_move_what_its_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, target: Project
) -> None:
    w = world
    resp = await _move(client, w, "for_rita", target)
    assert resp.status_code == 403, resp.text
    assert _error_code(resp) == REFUSED
    assert (await stored_seed(db_session, w)).project_id == w.project.id
    allowed = await _move(client, w, "for_mona", target)
    assert allowed.status_code == 200, allowed.text


async def test_the_web_move_form_refuses_a_move_the_rules_forbid(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, target: Project
) -> None:
    w = world
    token = _make_access_token(w.user("rita"), get_settings())
    resp = await client.post(
        f"/issue/{w.seed_key}/move/",
        data={"target_project_key": target.key},
        cookies={"access_token": token},
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=False,
    )
    assert resp.status_code == 422, resp.text
    assert (await stored_seed(db_session, w)).project_id == w.project.id


# ---------------------------------------------------------------------------
# Roles and administrators: one rule in both validators
# ---------------------------------------------------------------------------


async def _public_project_with_non_member_rule(db: AsyncSession, w: WorkflowWorld) -> tuple[Project, Issue]:
    project = ProjectFactory.build(key="WEWQ", identifier="wew-public", is_public=True)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    non_member = await db.scalar(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    assert non_member is not None
    db.add(
        WorkflowFieldRule(
            tracker_id=w.tracker.id, role_id=non_member.id, status_id=w.open.id, field_name="subject", rule="readonly"
        )
    )
    issue = await _ISSUES.create(
        db,
        project,
        IssueCreate(project_key=project.key, tracker_id=w.tracker.id, subject="Public"),
        w.user("ada"),
    )
    await db.commit()
    clear_role_cache(db)
    return project, issue


async def test_a_non_member_editor_is_held_to_the_non_member_roles_field_rules(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    _project, issue = await _public_project_with_non_member_rule(db_session, w)
    outsider = UserFactory.build(login="wew_outsider", status="active")
    db_session.add(outsider)
    await db_session.flush()
    data = IssueUpdate(subject="Renamed", lock_version=issue.lock_version)
    with pytest.raises(AppError) as refused:
        await WorkflowService().check_write(db_session, WorkflowWrite(issue, data, issue.status_id), outsider)
    assert refused.value.code == "workflow_field_readonly"


async def test_non_member_transition_uses_the_non_member_role_over_rest(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    _project, issue = await _public_project_with_non_member_rule(db_session, w)
    outsider = UserFactory.build(login="wew_transition_outsider", status="active")
    db_session.add(outsider)
    role = await db_session.scalar(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    assert role is not None
    role.permissions = list(set(role.permissions) | {"view_issues", "edit_issues"})
    await db_session.flush()
    clear_role_cache(db_session)
    w.users["outsider"] = outsider
    payload = {"status_id": w.closed.id, "lock_version": issue.lock_version}
    url = f"/issues/{issue.display_key}/"

    denied = await _send(client, w, "outsider", "PATCH", url, payload)
    assert denied.status_code == 422, denied.text
    assert _error_code(denied) == "workflow_transition_denied"

    await WorkflowService().create_transition(
        db_session,
        TransitionCreate(tracker_id=w.tracker.id, role_id=role.id, old_status_id=w.open.id, new_status_id=w.closed.id),
    )
    allowed = await _send(client, w, "outsider", "PATCH", url, payload)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["status"]["id"] == w.closed.id


async def test_field_rules_fail_closed_for_a_user_without_a_role(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    stranger = UserFactory.build(login="wew_stranger", status="active")
    db_session.add(stranger)
    await db_session.flush()
    seed = await stored_seed(db_session, w)
    data = IssueUpdate(subject="Renamed", lock_version=seed.lock_version)
    with pytest.raises(AppError) as refused:
        await WorkflowService().validate_field_rules(db_session, seed, data, stranger, seed.status_id)
    assert refused.value.code == "workflow_no_project_role"


async def test_an_administrator_bypasses_only_inside_the_keys_project_limit(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    seed = await stored_seed(db_session, w)
    admin = w.user("ada")
    data = IssueUpdate(fixed_version_id=w.second.id, estimated_hours=None, lock_version=seed.lock_version)
    workflow = WorkflowService()
    transition_write = WorkflowWrite(seed, {}, w.closed.id)
    field_write = WorkflowWrite(seed, data, seed.status_id)
    with bound_scope(ProjectScope(frozenset({w.project.id}))):
        await workflow.check_write(db_session, transition_write, admin)
        await workflow.check_write(db_session, field_write, admin)
    with bound_scope(ProjectScope(frozenset({w.project.id + 100000}))):
        with pytest.raises(AppError) as transition:
            await workflow.check_write(db_session, transition_write, admin)
        assert transition.value.code == "workflow_transition_denied"
        with pytest.raises(AppError) as fields:
            await workflow.check_write(db_session, field_write, admin)
        assert fields.value.code == "workflow_no_project_role"


# ---------------------------------------------------------------------------
# Bookkeeping outside field rules
# ---------------------------------------------------------------------------


async def test_sprint_completion_moves_an_issue_whose_sprint_is_read_only(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    db = db_session
    reporter = await db.scalar(select(Role).where(Role.name == "WEW Reporter"))
    assert reporter is not None
    sprint = Sprint(project_id=w.project.id, name="WEW Sprint 1", status="active")
    db.add(sprint)
    await db.flush()
    db.add(
        WorkflowFieldRule(
            tracker_id=w.tracker.id, role_id=reporter.id, status_id=w.open.id, field_name="sprint_id", rule="readonly"
        )
    )
    seed = await stored_seed(db, w)
    seed.sprint_id = sprint.id
    await db.commit()
    await SprintService().complete_sprint(db, sprint, w.user("rita"))
    await db.commit()
    assert (await stored_seed(db, w)).sprint_id is None


async def test_the_parent_roll_up_is_not_judged_by_field_rules(db_session: AsyncSession, world: WorkflowWorld) -> None:
    w = world
    db = db_session
    reporter = await db.scalar(select(Role).where(Role.name == "WEW Reporter"))
    assert reporter is not None
    # The parent (the seed) sits in Closed, where its progress is read-only for a Reporter.
    db.add(
        WorkflowFieldRule(
            tracker_id=w.tracker.id,
            role_id=reporter.id,
            status_id=w.closed.id,
            field_name="done_ratio",
            rule="readonly",
        )
    )
    seed = await stored_seed(db, w)
    seed.status_id = w.closed.id
    child = await _ISSUES.create(
        db,
        w.project,
        IssueCreate(
            project_key=w.project.key, tracker_id=w.tracker.id, subject="Child", parent_id=w.seed_id, estimated_hours=1
        ),
        w.user("ada"),
    )
    await db.commit()
    clear_role_cache(db)
    # rita may set the child's progress (no rule in Open); the parent's progress follows.
    await _ISSUES.update(db, child, IssueUpdate(done_ratio=50, lock_version=child.lock_version), w.user("rita"))
    await db.commit()
    assert (await stored_seed(db, w)).done_ratio == 50


async def test_someone_else_editing_a_pattern_must_be_allowed_its_template_status(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    """mona's series creates in Closed; rita, who may not, cannot put her content into it."""
    w = world
    service = RecurringPatternService()
    pattern = await service.create(db_session, w.project, _pattern(w, w.closed.id), w.user("mona"))
    await db_session.commit()
    edit = RecurringPatternUpdate(template_subject="Rita's text", lock_version=pattern.lock_version)
    with pytest.raises(AppError) as refused:
        await service.update(db_session, pattern, edit, w.user("rita"))
    assert refused.value.code == "workflow_transition_denied"
    # Refused before anything changed; the author's own edits are not judged again.
    own = RecurringPatternUpdate(template_subject="Mona's text", lock_version=pattern.lock_version)
    await service.update(db_session, pattern, own, w.user("mona"))


@pytest.mark.parametrize("operation", ["change_tracker", "split"])
async def test_recurring_template_change_checks_the_destination_status(
    db_session: AsyncSession, world: WorkflowWorld, operation: str
) -> None:
    w = world
    service = RecurringPatternService()
    original = _pattern(w, w.closed.id)
    pattern = await service.create(db_session, w.project, original, w.user("mona"))
    destination = TrackerFactory.build(default_status_id=w.open.id)
    db_session.add(destination)
    await db_session.flush()

    with pytest.raises(AppError, match="Transition from status") as refused:
        if operation == "change_tracker":
            update = RecurringPatternUpdate(template_tracker_id=destination.id, lock_version=pattern.lock_version)
            await service.update(db_session, pattern, update, w.user("mona"))
        else:
            data = original.model_copy(update={"template_tracker_id": destination.id})
            await service.split_from(db_session, pattern, datetime(2026, 12, 2, 9, tzinfo=UTC), data, w.user("mona"))

    assert refused.value.code == "workflow_transition_denied"
    assert pattern.template_tracker_id == w.tracker.id
    assert pattern.until is None


async def test_a_move_lands_only_in_a_status_the_mover_may_create_in_there(
    client: AsyncClient, db_session: AsyncSession, world: WorkflowWorld, target: Project
) -> None:
    w = world
    seed = await stored_seed(db_session, w)
    seed.status_id = w.closed.id
    await db_session.commit()
    # mona may close issues here, but her role in the target project has no transition to Closed.
    resp = await _move(client, w, "mona", target)
    assert resp.status_code == 422, resp.text
    assert _error_code(resp) == "workflow_transition_denied"
    assert (await stored_seed(db_session, w)).project_id == w.project.id
    assert (await _move(client, w, "ada", target)).status_code == 200
