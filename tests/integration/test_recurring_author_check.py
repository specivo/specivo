"""Recurring generation checks the pattern's author (world: ``on_behalf_recurring_world``).

Before each run the author must be active and hold ``add_issues`` in the
project: people, agents working for a person and autonomous agents alike.
When not, nothing is created, each due occurrence is recorded as skipped with
``author_inactive`` or ``author_not_permitted`` (naming ``add_issues``), one
``recurring_author_refused`` row is audited per run that skipped something,
and the pattern stays as it is: when access returns, the next occurrence is
generated. Administrators pass without a membership, by the stored-account
rule (an administrator agent only while its person is an active administrator).

Someone who manages the project's recurring tasks can take a series over
(REST and the service here; MCP in ``test_mcp_recurring_writes_on_behalf``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import ConflictError, PermissionDeniedError
from specivo.models.recurrence_exception import REASON_AUTHOR_INACTIVE, REASON_AUTHOR_NOT_PERMITTED
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.schemas.recurring_pattern import OccurrenceOverride
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.services.recurring_skip_reasons import skip_reason_label, skip_reason_text, skip_views
from specivo.tasks import recurring
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    REFUSED,
    World,
    build_world,
    exceptions_of,
    issues_of,
    join,
    leave,
    new_pattern,
    refusals,
    stored_pattern,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Two days and an hour after the first occurrence: three are due, the fourth is inside the one-day lead time.
NOW = DTSTART + timedelta(days=2, hours=1)
DUE = [DTSTART + timedelta(days=d) for d in range(3)]
AHEAD = DTSTART + timedelta(days=3)
LATER = NOW + timedelta(days=1)

_service = RecurringPatternService()

Change = Callable[[AsyncSession, World, str], Awaitable[None]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RAC")


async def _materialize(db: AsyncSession, pattern_id: int, now: datetime = NOW) -> int:
    pattern = await stored_pattern(db, pattern_id)
    assert pattern is not None
    created = await _service.materialize(db, pattern, now)
    await db.commit()
    return len(created)


async def _author_refusals(db: AsyncSession, author_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == author_id, SecurityAuditLog.event_type == "recurring_author_refused"
    )
    return list(await db.scalars(stmt))


async def _role(db: AsyncSession, w: World, name: str, permissions: list[str]) -> Role:
    role = Role(name=f"RAC {name}", permissions=permissions, builtin=0)
    db.add(role)
    await db.flush()
    return role


# Ways to take an author's access away and give it back; each named for the issue's cases.


async def _deactivate(db: AsyncSession, w: World, who: str) -> None:
    w.user(who).status = "locked"
    await db.commit()


async def _reactivate(db: AsyncSession, w: World, who: str) -> None:
    w.user(who).status = "active"
    await db.commit()


async def _remove(db: AsyncSession, w: World, who: str) -> None:
    await leave(db, w.user(who), w.home)


async def _rejoin(db: AsyncSession, w: World, who: str) -> None:
    await join(db, w.user(who), w.home, w.roles["Planner"])
    await db.commit()
    clear_role_cache(db)


async def _demote(db: AsyncSession, w: World, who: str) -> None:
    """Keep *who* in ``home`` with a role that may view but not add issues."""
    await leave(db, w.user(who), w.home)
    await join(db, w.user(who), w.home, await _role(db, w, "Viewer", ["view_issues"]))
    await db.commit()
    clear_role_cache(db)


async def _promote(db: AsyncSession, w: World, who: str) -> None:
    await leave(db, w.user(who), w.home)
    await _rejoin(db, w, who)


_CASES: dict[str, tuple[str, Change, Change, str, str | None]] = {
    "deactivated agent": ("loner", _deactivate, _reactivate, REASON_AUTHOR_INACTIVE, None),
    "agent removed from the project": ("loner", _remove, _rejoin, REASON_AUTHOR_NOT_PERMITTED, "add_issues"),
    "agent for a person removed from the project": (
        "for_alex",
        _remove,
        _rejoin,
        REASON_AUTHOR_NOT_PERMITTED,
        "add_issues",
    ),
    "deactivated person": ("alex", _deactivate, _reactivate, REASON_AUTHOR_INACTIVE, None),
    "person removed from the project": ("alex", _remove, _rejoin, REASON_AUTHOR_NOT_PERMITTED, "add_issues"),
    "person without add_issues": ("alex", _demote, _promote, REASON_AUTHOR_NOT_PERMITTED, "add_issues"),
}


@pytest.mark.parametrize("case", list(_CASES))
async def test_a_refused_author_creates_nothing_records_skips_audits_once_and_resumes(
    db_session: AsyncSession, world: World, case: str
) -> None:
    w = world
    author, take_away, give_back, reason, permission = _CASES[case]
    pattern = await new_pattern(db_session, w, author, f"By {author}")
    await take_away(db_session, w, author)

    assert await _materialize(db_session, pattern.id) == 0

    assert await issues_of(db_session, pattern.id) == []
    skips = await exceptions_of(db_session, pattern.id)
    assert [(e.occurrence_at, e.kind, e.reason, e.missing_permission) for e in skips] == [
        (d, "skip", reason, permission) for d in DUE
    ]
    stored = await stored_pattern(db_session, pattern.id)
    assert stored is not None and stored.enabled and stored.author_id == w.user(author).id
    [row] = await _author_refusals(db_session, w.user(author).id)
    assert (row.resource_type, row.resource_id, row.project_id, row.permission) == (
        "recurring_pattern",
        pattern.id,
        w.home.id,
        permission,
    )
    assert row.details == {"reason": reason, "skipped": len(DUE)}
    # The author's own refusal is not the person's: no ``on_behalf_of_refused`` row.
    assert await refusals(db_session, w.user(author)) == []

    # A second run finds nothing new to skip: no issue, no skip, no audit row.
    assert await _materialize(db_session, pattern.id) == 0
    assert len(await exceptions_of(db_session, pattern.id)) == len(DUE)
    assert len(await _author_refusals(db_session, w.user(author).id)) == 1

    await give_back(db_session, w, author)
    assert await _materialize(db_session, pattern.id) == 1
    [issue] = await issues_of(db_session, pattern.id)
    assert issue.original_occurrence_at == AHEAD and issue.author_id == w.user(author).id
    assert len(await exceptions_of(db_session, pattern.id)) == len(DUE)


async def test_a_later_run_that_skips_again_writes_another_row(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "loner", "Loner check")
    await _deactivate(db_session, w, "loner")
    assert await _materialize(db_session, pattern.id) == 0
    assert await _materialize(db_session, pattern.id, LATER) == 0

    assert len(await exceptions_of(db_session, pattern.id)) == len(DUE) + 1
    rows = await _author_refusals(db_session, w.user("loner").id)
    assert sorted(row.details["skipped"] for row in rows) == [1, len(DUE)]


async def test_a_flexible_pattern_skips_its_due_occurrences_at_once(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Flexible", anchor_mode="flexible")
    await _remove(db_session, w, "alex")

    assert await _materialize(db_session, pattern.id) == 0
    assert [(e.occurrence_at, e.reason) for e in await exceptions_of(db_session, pattern.id)] == [
        (d, REASON_AUTHOR_NOT_PERMITTED) for d in DUE
    ]
    await _rejoin(db_session, w, "alex")
    assert await _materialize(db_session, pattern.id) == 1
    assert [i.original_occurrence_at for i in await issues_of(db_session, pattern.id)] == [AHEAD]


async def test_the_persons_refusal_is_named_before_the_agents_own(db_session: AsyncSession, world: World) -> None:
    """``for_priya`` may add issues in ``home``, priya may not: the reason is the person's, as before."""
    w = world
    pattern = await new_pattern(db_session, w, "for_priya", "Priya check")

    assert await _materialize(db_session, pattern.id) == 0
    assert {(e.reason, e.missing_permission) for e in await exceptions_of(db_session, pattern.id)} == {
        (REFUSED, "add_issues")
    }
    assert await _author_refusals(db_session, w.user("for_priya").id) == []
    assert len(await refusals(db_session, w.user("for_priya"))) == 1


async def test_an_inactive_agent_is_refused_before_its_persons_check(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_priya", "Priya check")
    await _deactivate(db_session, w, "for_priya")

    assert await _materialize(db_session, pattern.id) == 0
    assert {e.reason for e in await exceptions_of(db_session, pattern.id)} == {REASON_AUTHOR_INACTIVE}
    assert await refusals(db_session, w.user("for_priya")) == []


# ---------------------------------------------------------------------------
# Administrators and normal authors
# ---------------------------------------------------------------------------


async def test_an_admin_author_outside_the_project_generates(db_session: AsyncSession, world: World) -> None:
    w = world
    admin = AdminUserFactory.build(login="rac_admin", status="active")
    db_session.add(admin)
    await db_session.commit()
    w.users["admin"] = admin
    pattern = await new_pattern(db_session, w, "admin", "Admin check")

    assert await _materialize(db_session, pattern.id) == len(DUE) + 1
    assert await exceptions_of(db_session, pattern.id) == []
    assert await _author_refusals(db_session, admin.id) == []


@pytest.mark.parametrize("person_is_admin", [True, False])
async def test_an_admin_agent_outside_the_project_counts_as_admin_only_for_an_admin_person(
    db_session: AsyncSession, world: World, person_is_admin: bool
) -> None:
    """The agent is in no project. Its person is an administrator, or a ``home`` member who may add issues."""
    w = world
    person = UserFactory.build(login="rac_boss", status="active", is_admin=person_is_admin)
    db_session.add(person)
    await db_session.flush()
    if not person_is_admin:
        await join(db_session, person, w.home, w.roles["Planner"])
    agent = ServiceAccountFactory.build(login="rac_admin_agent", status="active", is_admin=True, works_for_id=person.id)
    db_session.add(agent)
    await db_session.commit()
    w.users["admin_agent"] = agent
    pattern = await new_pattern(db_session, w, "admin_agent", "Admin agent check")

    created = await _materialize(db_session, pattern.id)

    if person_is_admin:
        assert created == len(DUE) + 1
        assert await exceptions_of(db_session, pattern.id) == []
    else:
        # The person may add issues; the agent's administrator rights are held back and it has no role.
        assert created == 0
        assert {(e.reason, e.missing_permission) for e in await exceptions_of(db_session, pattern.id)} == {
            (REASON_AUTHOR_NOT_PERMITTED, "add_issues")
        }


@pytest.mark.parametrize("author", ["alex", "for_alex", "loner"])
async def test_an_author_with_access_generates_as_before(db_session: AsyncSession, world: World, author: str) -> None:
    w = world
    pattern = await new_pattern(db_session, w, author, f"By {author}")

    assert await _materialize(db_session, pattern.id) == len(DUE) + 1
    assert await exceptions_of(db_session, pattern.id) == []
    assert await _author_refusals(db_session, w.user(author).id) == []


# ---------------------------------------------------------------------------
# Skip reasons as each caller sees them
# ---------------------------------------------------------------------------


async def test_the_author_reasons_are_shown_to_managers_only(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Person check")
    await _remove(db_session, w, "alex")
    await _materialize(db_session, pattern.id)
    skips = await exceptions_of(db_session, pattern.id)

    [detailed, *_] = skip_views(skips, detailed=True)
    assert skip_reason_text(detailed) == "author_not_permitted, missing add_issues"
    assert str(skip_reason_label(detailed)) == "The pattern's author may not add issues"
    [plain, *_] = skip_views(skips, detailed=False)
    assert (plain.reason, plain.missing_permission, skip_reason_text(plain)) == ("generator", None, "generator")


# ---------------------------------------------------------------------------
# Taking a series over
# ---------------------------------------------------------------------------


async def _send(client: AsyncClient, w: World, who: str, body: dict, pattern_id: int) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    url = f"/api/v1/projects/{w.home.key}/recurring-patterns/{pattern_id}/take-over/"
    return await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})


async def test_a_manager_takes_over_a_series_whose_author_left_and_it_resumes(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Handed over")
    await _remove(db_session, w, "alex")
    assert await _materialize(db_session, pattern.id) == 0

    stored = await stored_pattern(db_session, pattern.id)
    assert stored is not None
    resp = await _send(client, w, "sam", {"lock_version": stored.lock_version}, pattern.id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["author_id"] == w.user("sam").id

    assert await _materialize(db_session, pattern.id) == 1
    [issue] = await issues_of(db_session, pattern.id)
    assert (issue.original_occurrence_at, issue.author_id) == (AHEAD, w.user("sam").id)


async def test_a_stale_lock_version_is_a_conflict(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None
    resp = await _send(client, w, "sam", {"lock_version": stored.lock_version + 1}, w.pattern_id)
    assert resp.status_code == 409, resp.text
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None and stored.author_id == w.user("alex").id


async def test_a_caller_without_manage_recurring_tasks_may_not_take_over(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None
    resp = await _send(client, w, "dana", {"lock_version": stored.lock_version}, w.pattern_id)
    assert resp.status_code == 403, resp.text
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None and stored.author_id == w.user("alex").id


async def test_a_manager_without_add_issues_may_not_take_over(db_session: AsyncSession, world: World) -> None:
    w = world
    await leave(db_session, w.user("sam"), w.home)
    await join(db_session, w.user("sam"), w.home, await _role(db_session, w, "Organizer", ["manage_recurring_tasks"]))
    await db_session.commit()
    clear_role_cache(db_session)
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None

    with pytest.raises(PermissionDeniedError):
        await _service.take_over(db_session, pattern, w.user("sam"), lock_version=pattern.lock_version)


async def test_a_private_pattern_needs_set_issues_private_to_take_over(db_session: AsyncSession, world: World) -> None:
    w = world
    await leave(db_session, w.user("alex"), w.home)
    await join(db_session, w.user("alex"), w.home, await _role(db_session, w, "Owner", ["*"]))
    await db_session.commit()
    clear_role_cache(db_session)
    pattern = await new_pattern(db_session, w, "alex", "Private check", is_private=True)

    with pytest.raises(PermissionDeniedError):
        await _service.take_over(db_session, pattern, w.user("sam"), lock_version=pattern.lock_version)


async def test_taking_over_ones_own_pattern_changes_nothing(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    version = pattern.lock_version
    result = await _service.take_over(db_session, pattern, w.user("alex"), lock_version=version)
    await db_session.commit()
    assert result.author_id == w.user("alex").id and result.lock_version == version


async def test_a_stale_lock_version_is_refused_by_the_service(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    with pytest.raises(ConflictError):
        await _service.take_over(db_session, pattern, w.user("sam"), lock_version=pattern.lock_version - 1)


async def test_the_rest_occurrence_list_shows_the_author_reason_to_managers(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Listed")
    await _remove(db_session, w, "alex")
    await _materialize(db_session, pattern.id)

    url = f"/api/v1/projects/{w.home.key}/recurring-patterns/{pattern.id}/occurrences/"
    seen = {}
    for who in ("sam", "dana"):
        token = _make_access_token(w.user(who), get_settings())
        resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        seen[who] = {(s["reason"], s["missing_permission"]) for s in resp.json()["skipped"]}
    assert seen == {"sam": {(REASON_AUTHOR_NOT_PERMITTED, "add_issues")}, "dana": {("generator", None)}}


async def _taken_over(db: AsyncSession, user_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == user_id, SecurityAuditLog.event_type == "recurring_pattern_taken_over"
    )
    return list(await db.scalars(stmt))


async def _organizer(db: AsyncSession, w: World, who: str) -> None:
    """Keep *who* in ``home`` with a role that sees issues and manages recurring tasks but may not add issues."""
    await leave(db, w.user(who), w.home)
    organizer = await _role(db, w, f"Organizer {who}", ["view_issues", "manage_recurring_tasks"])
    await join(db, w.user(who), w.home, organizer)
    await db.commit()
    clear_role_cache(db)


async def test_an_author_who_lost_set_issues_private_skips_a_private_series(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    await leave(db_session, w.user("alex"), w.home)
    await join(db_session, w.user("alex"), w.home, await _role(db_session, w, "Owner", ["*"]))
    await db_session.commit()
    clear_role_cache(db_session)
    pattern = await new_pattern(db_session, w, "alex", "Private check", is_private=True)
    await _promote(db_session, w, "alex")  # back to Planner: may add issues, may not make them private

    assert await _materialize(db_session, pattern.id) == 0
    assert {(e.reason, e.missing_permission) for e in await exceptions_of(db_session, pattern.id)} == {
        (REASON_AUTHOR_NOT_PERMITTED, "set_issues_private")
    }
    [row] = await _author_refusals(db_session, w.user("alex").id)
    assert row.permission == "set_issues_private"


async def test_a_system_account_author_is_inactive(db_session: AsyncSession, world: World) -> None:
    w = world
    system = UserFactory.build(login="$rac_bot", status="active", password_hash=None)
    db_session.add(system)
    await db_session.flush()
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    pattern.author_id = system.id
    await db_session.commit()

    assert await _materialize(db_session, w.pattern_id) == 0
    assert {e.reason for e in await exceptions_of(db_session, w.pattern_id)} == {REASON_AUTHOR_INACTIVE}


async def test_a_due_override_becomes_an_author_skip(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await _service.override_occurrence(
        db_session, pattern, DUE[0], OccurrenceOverride(subject="Special"), w.user("alex")
    )
    await db_session.commit()
    await _remove(db_session, w, "alex")

    assert await _materialize(db_session, w.pattern_id) == 0
    first = (await exceptions_of(db_session, w.pattern_id))[0]
    assert (first.kind, first.reason, first.override_payload) == ("skip", REASON_AUTHOR_NOT_PERMITTED, None)


async def test_the_poller_commits_the_skips_and_the_audit_row(db_session: AsyncSession, world: World) -> None:
    w = world
    refused = await new_pattern(db_session, w, "loner", "Refused")
    await _deactivate(db_session, w, "loner")

    processed, created, errors = await recurring._generate_for_session(db_session, NOW, batch_size=10)

    assert (processed, errors) == (2, 0)
    assert created == len(DUE) + 1  # the world's own pattern, by alex
    assert {e.reason for e in await exceptions_of(db_session, refused.id)} == {REASON_AUTHOR_INACTIVE}
    assert len(await _author_refusals(db_session, w.user("loner").id)) == 1


async def test_creating_a_pattern_needs_add_issues_for_its_author(db_session: AsyncSession, world: World) -> None:
    w = world
    await _organizer(db_session, w, "sam")
    with pytest.raises(PermissionDeniedError):
        await new_pattern(db_session, w, "sam", "Never generated")


async def test_a_take_over_is_audited_with_the_previous_author(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await _service.take_over(db_session, pattern, w.user("sam"), lock_version=pattern.lock_version)
    await db_session.commit()

    [row] = await _taken_over(db_session, w.user("sam").id)
    assert (row.resource_id, row.project_id, row.details) == (
        w.pattern_id,
        w.home.id,
        {"previous_author_id": w.user("alex").id, "previous_author_person_id": None},
    )
    # Taking over one's own pattern again writes nothing.
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await _service.take_over(db_session, pattern, w.user("sam"), lock_version=pattern.lock_version)
    assert len(await _taken_over(db_session, w.user("sam").id)) == 1


async def test_an_admin_outside_the_project_may_take_over(db_session: AsyncSession, world: World) -> None:
    w = world
    admin = AdminUserFactory.build(login="rac_taker", status="active")
    db_session.add(admin)
    await db_session.commit()
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None

    result = await _service.take_over(db_session, pattern, admin, lock_version=pattern.lock_version)
    assert result.author_id == admin.id


async def test_an_agent_without_add_issues_may_not_take_over(db_session: AsyncSession, world: World) -> None:
    w = world
    await _organizer(db_session, w, "loner")
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    with pytest.raises(PermissionDeniedError):
        await _service.take_over(db_session, pattern, w.user("loner"), lock_version=pattern.lock_version)


async def test_an_agent_whose_person_may_not_add_issues_may_not_take_over(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _organizer(db_session, w, "alex")
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None
    resp = await _send(client, w, "for_alex", {"lock_version": stored.lock_version}, w.pattern_id)
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED
    rows = await refusals(db_session, w.user("for_alex"))
    assert {row.permission for row in rows} == {"add_issues"}


async def test_a_refused_author_cannot_take_over_their_own_pattern(db_session: AsyncSession, world: World) -> None:
    w = world
    await _organizer(db_session, w, "alex")
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    with pytest.raises(PermissionDeniedError):
        await _service.take_over(db_session, pattern, w.user("alex"), lock_version=pattern.lock_version)


async def test_issue_tracking_off_skips_the_due_occurrences_and_the_series_resumes_when_on(
    db_session: AsyncSession, world: World
) -> None:
    """Nobody could see an issue in such a project: the run creates none, records why, and audits nothing."""
    from sqlalchemy import delete

    from specivo.models.project import EnabledModule
    from specivo.models.recurrence_exception import REASON_ISSUE_TRACKING_OFF

    w = world
    pattern = await new_pattern(db_session, w, "alex", "Module off")
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == w.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()

    assert await _materialize(db_session, pattern.id) == 0
    assert await issues_of(db_session, pattern.id) == []
    skips = await exceptions_of(db_session, pattern.id)
    assert [(e.occurrence_at, e.kind, e.reason, e.missing_permission) for e in skips] == [
        (d, "skip", REASON_ISSUE_TRACKING_OFF, None) for d in DUE
    ]
    assert await _author_refusals(db_session, w.user("alex").id) == []
    assert await refusals(db_session, w.user("alex")) == []
    [view] = skip_views(skips[:1], detailed=True)
    assert str(skip_reason_label(view)) == "Issue tracking is off in the project"
    assert skip_reason_text(view) == REASON_ISSUE_TRACKING_OFF

    db_session.add(EnabledModule(project_id=w.home.id, name="issue_tracking"))
    await db_session.commit()
    assert await _materialize(db_session, pattern.id) == 1
    [issue] = await issues_of(db_session, pattern.id)
    assert issue.original_occurrence_at == AHEAD
