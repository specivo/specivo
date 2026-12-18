"""Recurring patterns: run bookkeeping outside the lock, take-over on the web, audit trail, deleted persons.

World: ``on_behalf_recurring_world`` (``alex`` a Planner, ``sam`` a
Scheduler, ``dana`` a Reporter in ``home``; ``for_alex`` works for alex).

- A generation run (``last_run_at``, the rotation cursor) leaves
  ``lock_version`` and ``updated_at`` alone: an update or take-over with the
  version read before the run still saves; a row changed between the check
  and the flush answers 409, not 500, for every write of the pattern.
- A run reads the pattern again and locks it: one disabled, made private or
  taken over after the poller loaded its batch runs as it is now; a failed
  run puts its bookkeeping back on the object; an empty update is a no-op.
- The pattern page shows the author and the last writer and, to managers, a
  **Take over** button, made prominent while skips list a refusal; the
  previous author is notified; a take-over refused for the caller's own
  ``add_issues`` or ``set_issues_private`` is audited as ``access_denied``;
  the take-over is prominent only for refusals recorded after the last save.
- The last writer's refusal is audited per pattern, naming it; a save, skip
  or delete by someone other than the author is audited.
- A deleted person never matches: a series stopped for them stays stopped.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from specivo.core.config import get_settings
from specivo.core.exceptions import ConflictError
from specivo.mcp.audit_hold import drain
from specivo.models.notification import Notification
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.schemas.recurring_pattern import OccurrenceOverride, RecurringPatternCreate, RecurringPatternUpdate
from specivo.services.auth_service import _make_access_token
from specivo.services.notification_render import render_notifications
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_generation import RecurringGenerator
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    World,
    build_world,
    exceptions_of,
    issues_of,
    join,
    leave,
    new_pattern,
    pattern_body,
    refusals,
    stored_pattern,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Two days and an hour after the first occurrence: three are due, the fourth is inside the one-day lead time.
NOW = DTSTART + timedelta(days=2, hours=1)

_service = RecurringPatternService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RFU")


def _token(w: World, who: str) -> str:
    return w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    url = f"/api/v1/projects/{w.home.key}/recurring-patterns/{url}"
    return await client.request(method, url, json=body, headers={"Authorization": f"Bearer {_token(w, who)}"})


async def _stored(db: AsyncSession, pattern_id: int) -> RecurringPattern:
    pattern = await stored_pattern(db, pattern_id)
    assert pattern is not None
    return pattern


async def _materialize(db: AsyncSession, pattern_id: int, now: datetime = NOW) -> int:
    created = await _service.materialize(db, await _stored(db, pattern_id), now)
    await db.commit()
    return len(created)


async def _with_role(db: AsyncSession, w: World, who: str, permissions: list[str]) -> None:
    """Give *who* exactly one role in ``home``: *permissions*."""
    role = Role(name=f"RFU {who} {' '.join(permissions)}", permissions=permissions, builtin=0)
    db.add(role)
    await db.flush()
    await leave(db, w.user(who), w.home)
    await join(db, w.user(who), w.home, role)
    await db.commit()
    clear_role_cache(db)


async def _audit(db: AsyncSession, event: str, user_id: int) -> list[SecurityAuditLog]:
    await drain()
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == event, SecurityAuditLog.user_id == user_id)
    return list(await db.scalars(stmt.order_by(SecurityAuditLog.id)))


async def _saved_an_hour_ago(db: AsyncSession, pattern_id: int) -> None:
    """Move the pattern's last save an hour back: the test runs in one transaction, where ``now()`` stands still."""
    await db.execute(
        text("UPDATE recurring_patterns SET updated_at = updated_at - interval '1 hour' WHERE id = :id"),
        {"id": pattern_id},
    )
    await db.commit()


async def _page(client: AsyncClient, w: World, who: str, pattern_id: int) -> str:
    client.cookies.set("access_token", _make_access_token(w.user(who), get_settings()))
    page = await client.get(f"/projects/{w.home.key}/recurring-patterns/{pattern_id}/")
    assert page.status_code == 200, page.text
    return page.text


# ---------------------------------------------------------------------------
# Run bookkeeping stays out of the optimistic lock
# ---------------------------------------------------------------------------


async def test_a_run_leaves_the_version_so_an_update_read_before_it_saves(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    rotation = {"user_ids": [w.user("alex").id, w.user("sam").id]}
    pattern = await new_pattern(db_session, w, "alex", "Rotating", assignee_rotation=rotation)
    before = await _stored(db_session, pattern.id)
    version, updated_at = before.lock_version, before.updated_at

    assert await _materialize(db_session, pattern.id) == 4
    after = await _stored(db_session, pattern.id)
    assert (after.lock_version, after.updated_at) == (version, updated_at)
    assert after.last_run_at == NOW
    assert after.last_generated_occurrence_at == DTSTART + timedelta(days=3)
    assert after.rotation_index == 4  # the cursor moved once per generated occurrence, stored

    resp = await _send(client, w, "alex", "PATCH", f"{pattern.id}/", {"name": "Renamed", "lock_version": version})
    assert resp.status_code == 200, resp.text
    assert resp.json()["lock_version"] == version + 1


async def test_a_take_over_with_the_version_read_before_a_run_succeeds(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    version = (await _stored(db_session, w.pattern_id)).lock_version
    assert await _materialize(db_session, w.pattern_id) == 4

    resp = await _send(client, w, "sam", "POST", f"{w.pattern_id}/take-over/", {"lock_version": version})
    assert resp.status_code == 200, resp.text
    assert resp.json()["author_id"] == w.user("sam").id


async def test_a_row_changed_between_check_and_flush_is_a_conflict(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await _stored(db_session, w.pattern_id)
    # Another writer moves the version after this one checked it.
    await db_session.execute(
        text("UPDATE recurring_patterns SET lock_version = lock_version + 1 WHERE id = :id"), {"id": pattern.id}
    )
    data = RecurringPatternUpdate(name="Late", lock_version=pattern.lock_version)
    with pytest.raises(ConflictError):
        await _service.update(db_session, pattern, data, w.user("alex"))
    await db_session.rollback()


async def _bump_version(db: AsyncSession, pattern_id: int, assignments: str = "") -> None:
    """Another writer saves the pattern (raw SQL, so the caller's object keeps what it read), committed."""
    sets = "lock_version = lock_version + 1" + (f", {assignments}" if assignments else "")
    await db.execute(text(f"UPDATE recurring_patterns SET {sets} WHERE id = :id"), {"id": pattern_id})
    await db.commit()


async def _loaded_for_run(db: AsyncSession, pattern_id: int) -> RecurringPattern:
    """*pattern_id* as the poller loads it before running its batch."""
    [pattern] = [p for p in await _service.list_enabled(db, offset=0, limit=1000) if p.id == pattern_id]
    return pattern


async def test_a_pattern_disabled_after_the_batch_was_loaded_creates_nothing(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await _loaded_for_run(db_session, w.pattern_id)
    await _bump_version(db_session, w.pattern_id, "enabled = false")

    assert await _service.materialize(db_session, pattern, NOW) == []
    assert await issues_of(db_session, w.pattern_id) == []
    assert pattern.enabled is False  # the caller's object was read afresh


async def test_a_privacy_change_after_the_batch_was_loaded_is_generated(db_session: AsyncSession, world: World) -> None:
    w = world
    await _with_role(db_session, w, "alex", ["*"])
    pattern = await _loaded_for_run(db_session, w.pattern_id)
    await _bump_version(db_session, w.pattern_id, "is_private = true")

    assert len(await _service.materialize(db_session, pattern, NOW)) == 4
    assert {issue.is_private for issue in await issues_of(db_session, w.pattern_id)} == {True}


async def test_a_take_over_after_the_batch_was_loaded_runs_as_the_new_author(
    db_session: AsyncSession, world: World
) -> None:
    """Alex, the old author, may no longer add issues: a run from the old state would skip everything for alex."""
    w = world
    pattern = await _loaded_for_run(db_session, w.pattern_id)
    await leave(db_session, w.user("alex"), w.home)
    sam = w.user("sam").id
    await _bump_version(
        db_session,
        w.pattern_id,
        f"author_id = {sam}, author_person_id = NULL, last_written_by_id = {sam}, last_writer_person_id = NULL",
    )

    assert len(await _service.materialize(db_session, pattern, NOW)) == 4
    assert {issue.author_id for issue in await issues_of(db_session, w.pattern_id)} == {sam}
    assert await exceptions_of(db_session, w.pattern_id) == []


async def test_bookkeeping_of_a_pattern_whose_version_moved_is_stale(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await _stored(db_session, w.pattern_id)
    await _bump_version(db_session, w.pattern_id)
    with pytest.raises(StaleDataError):
        await RecurringGenerator._record_run(db_session, pattern, NOW, [])
    await db_session.rollback()


async def test_a_failed_run_puts_the_bookkeeping_back_on_the_pattern(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    rotation = {"user_ids": [w.user("alex").id, w.user("sam").id]}
    pattern = await new_pattern(db_session, w, "alex", "Rotating", assignee_rotation=rotation)
    pattern = await _stored(db_session, pattern.id)
    record_run = RecurringGenerator._record_run

    async def record_then_fail(*args: Any) -> None:
        await record_run(*args)
        raise RuntimeError("the run fails after its bookkeeping")

    monkeypatch.setattr(RecurringPatternService, "_record_run", staticmethod(record_then_fail))
    savepoint = await db_session.begin_nested()
    with pytest.raises(RuntimeError):
        await _service.materialize(db_session, pattern, NOW)
    await savepoint.rollback()

    state = inspect(pattern).dict
    assert (state["rotation_index"], state["last_run_at"], state["last_generated_occurrence_at"]) == (0, None, None)
    await db_session.commit()
    monkeypatch.undo()
    assert await _materialize(db_session, pattern.id) == 4  # the next run starts from the stored cursor
    assert (await _stored(db_session, pattern.id)).rotation_index == 4


async def test_an_update_that_changes_nothing_is_a_no_op(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    version = (await _stored(db_session, w.pattern_id)).lock_version
    resp = await _send(client, w, "for_alex", "PATCH", f"{w.pattern_id}/", {"lock_version": version})
    assert resp.status_code == 200, resp.text
    assert resp.json()["lock_version"] == version

    stored = await _stored(db_session, w.pattern_id)
    assert (stored.lock_version, stored.last_written_by_id) == (version, w.user("alex").id)
    assert await _audit(db_session, "recurring_pattern_written_by_other", w.user("for_alex").id) == []


async def test_a_take_over_racing_a_save_is_a_conflict_and_notifies_nobody(
    db_session: AsyncSession, world: World
) -> None:
    """The take-over flushes before it notifies: the lost lock is a 409, not swallowed by the notification."""
    w = world
    alex_id = w.user("alex").id  # the rollback below expires the loaded users
    pattern = await _stored(db_session, w.pattern_id)
    await _bump_version(db_session, w.pattern_id)
    with pytest.raises(ConflictError, match="This pattern was changed by someone else"):
        await _service.take_over(db_session, pattern, w.user("sam"), lock_version=pattern.lock_version)
    await db_session.rollback()
    assert list(await db_session.scalars(select(Notification).where(Notification.user_id == alex_id))) == []
    assert (await _stored(db_session, w.pattern_id)).author_id == alex_id


_PATTERN_CHANGED = "This pattern was changed by someone else"
_ISSUE_CHANGED = "The issue of this occurrence was changed by someone else"


@pytest.mark.parametrize("write", ["take_over", "skip", "split", "delete", "override"])
async def test_a_write_losing_the_pattern_lock_at_its_flush_is_a_conflict(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    w = world
    pattern = await _stored(db_session, w.pattern_id)
    sam, occurrence = w.user("sam"), DTSTART + timedelta(days=5)

    async def lost_lock() -> None:
        raise StaleDataError("UPDATE statement on table 'recurring_patterns' expected to update 1 row(s)")

    monkeypatch.setattr(db_session, "flush", lost_lock)
    calls = {
        "take_over": lambda: _service.take_over(db_session, pattern, sam, lock_version=pattern.lock_version),
        "skip": lambda: _service.skip_occurrence(db_session, pattern, occurrence, sam),
        "split": lambda: _service.split_from(
            db_session, pattern, occurrence, RecurringPatternCreate(**pattern_body(w, "Split")), sam
        ),
        "delete": lambda: _service.delete(db_session, pattern, sam),
        "override": lambda: _service.override_occurrence(
            db_session, pattern, occurrence, OccurrenceOverride(subject="Moved"), sam
        ),
    }
    with pytest.raises(ConflictError, match=_PATTERN_CHANGED):
        await calls[write]()
    monkeypatch.undo()
    await db_session.rollback()


async def test_an_override_losing_the_issue_lock_names_the_issue(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    assert await _materialize(db_session, w.pattern_id) == 4
    pattern = await _stored(db_session, w.pattern_id)

    async def lost_lock(*_args: Any) -> None:
        raise StaleDataError("UPDATE statement on table 'issues' expected to update 1 row(s)")

    monkeypatch.setattr(RecurringPatternService, "_apply_override", lost_lock)
    with pytest.raises(ConflictError, match=_ISSUE_CHANGED):
        await _service.override_occurrence(
            db_session, pattern, DTSTART + timedelta(days=1), OccurrenceOverride(subject="Moved"), w.user("alex")
        )
    await db_session.rollback()


# ---------------------------------------------------------------------------
# Take over on the web page, the notification, refusals audited
# ---------------------------------------------------------------------------


async def test_the_page_shows_the_author_and_a_take_over_button_to_managers(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    html = await _page(client, w, "sam", w.pattern_id)
    assert "Author" in html and w.user("alex").display_name in html
    assert "confirmTakeOver()" in html
    assert "sp-recurring-note--warning" not in html

    html = await _page(client, w, "dana", w.pattern_id)
    assert "confirmTakeOver()" not in html


async def test_the_take_over_is_prominent_while_the_author_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await leave(db_session, w.user("alex"), w.home)
    await _saved_an_hour_ago(db_session, w.pattern_id)
    assert await _materialize(db_session, w.pattern_id) == 0

    html = await _page(client, w, "sam", w.pattern_id)
    assert "sp-recurring-note--warning" in html
    assert "The pattern&#39;s author may not add issues" in html or "The pattern's author may not add issues" in html

    # Taking it over resumes the series as sam: the occurrence not skipped yet is created.
    version = (await _stored(db_session, w.pattern_id)).lock_version
    resp = await _send(client, w, "sam", "POST", f"{w.pattern_id}/take-over/", {"lock_version": version})
    assert resp.status_code == 200, resp.text
    # The refusals were about alex: sam, the author now, is not told to take the series over.
    html = await _page(client, w, "sam", w.pattern_id)
    assert "sp-recurring-note--warning" not in html
    assert await _materialize(db_session, w.pattern_id) == 1
    [issue] = await issues_of(db_session, w.pattern_id)
    assert issue.author_id == w.user("sam").id


async def test_the_page_names_the_last_writer(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    version = (await _stored(db_session, w.pattern_id)).lock_version
    resp = await _send(client, w, "for_alex", "PATCH", f"{w.pattern_id}/", {"name": "Edited", "lock_version": version})
    assert resp.status_code == 200, resp.text

    html = await _page(client, w, "sam", w.pattern_id)
    assert "Last saved by" in html and w.user("for_alex").display_name in html


async def test_the_previous_author_is_notified_and_sees_the_pattern(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    version = (await _stored(db_session, w.pattern_id)).lock_version
    resp = await _send(client, w, "sam", "POST", f"{w.pattern_id}/take-over/", {"lock_version": version})
    assert resp.status_code == 200, resp.text

    stmt = select(Notification).where(Notification.user_id == w.user("alex").id)
    [row] = list(await db_session.scalars(stmt))
    assert (row.kind, row.reason, row.project_id, row.actor_id) == ("system", "author", w.home.id, w.user("sam").id)
    assert row.data["subject"] == {"type": "recurring_pattern", "id": w.pattern_id}
    assert row.group_key == f"system:recurring_pattern:{w.pattern_id}"
    assert [event["changes"] for event in row.data["events"]] == [[]]  # no raw author ids

    [view] = await render_notifications(db_session, w.user("alex"), [row])
    assert view.accessible
    assert view.title == f"{w.user('sam').display_name} took over a recurring series you authored"
    assert view.subject is not None and view.subject.title == "Daily check"
    assert view.url == f"/projects/{w.home.key}/recurring-patterns/{w.pattern_id}/"

    # Once alex may no longer see the pattern, the row says nothing about it.
    await leave(db_session, w.user("alex"), w.home)
    [view] = await render_notifications(db_session, w.user("alex"), [row])
    assert (view.accessible, view.subject, view.actors) == (False, None, [])


async def test_taking_over_ones_own_pattern_notifies_nobody(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await _stored(db_session, w.pattern_id)
    await _service.take_over(db_session, pattern, w.user("alex"), lock_version=pattern.lock_version)
    await db_session.commit()
    assert list(await db_session.scalars(select(Notification).where(Notification.user_id == w.user("alex").id))) == []


async def test_a_take_over_without_add_issues_is_audited_as_access_denied(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _with_role(db_session, w, "sam", ["view_issues", "manage_recurring_tasks"])
    version = (await _stored(db_session, w.pattern_id)).lock_version

    resp = await _send(client, w, "sam", "POST", f"{w.pattern_id}/take-over/", {"lock_version": version})
    assert resp.status_code == 403, resp.text
    [row] = await _audit(db_session, "access_denied", w.user("sam").id)
    assert (row.resource_type, row.resource_id, row.permission, row.project_id) == (
        "recurring_pattern",
        w.pattern_id,
        "add_issues",
        w.home.id,
    )
    assert row.details["action"] == "take_over" and row.details["author_id"] == w.user("alex").id
    assert (await _stored(db_session, w.pattern_id)).author_id == w.user("alex").id


async def test_a_take_over_of_a_private_series_without_set_issues_private_is_audited(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Sam sees the private series (its default assignee) and may add issues, not make them private."""
    w = world
    await _with_role(db_session, w, "alex", ["*"])
    pattern = await new_pattern(
        db_session, w, "alex", "Private", is_private=True, template_assigned_to_id=w.user("sam").id
    )
    await _with_role(db_session, w, "sam", ["view_issues", "add_issues", "manage_recurring_tasks"])

    resp = await _send(client, w, "sam", "POST", f"{pattern.id}/take-over/", {"lock_version": pattern.lock_version})
    assert resp.status_code == 403, resp.text
    [row] = await _audit(db_session, "access_denied", w.user("sam").id)
    assert (row.resource_id, row.permission) == (pattern.id, "set_issues_private")


async def test_an_agents_take_over_refused_for_its_person_is_not_access_denied(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """for_dana holds everything; dana may not manage recurring tasks: the guard's own row, not ``access_denied``."""
    w = world
    version = (await _stored(db_session, w.pattern_id)).lock_version
    resp = await _send(client, w, "for_dana", "POST", f"{w.pattern_id}/take-over/", {"lock_version": version})
    assert resp.status_code == 403, resp.text
    assert await _audit(db_session, "access_denied", w.user("for_dana").id) == []
    assert await refusals(db_session, w.user("for_dana"))


# ---------------------------------------------------------------------------
# The audit trail of writers
# ---------------------------------------------------------------------------


async def test_the_last_writers_refusals_are_audited_per_pattern(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    ids = []
    for name in ("First", "Second"):
        pattern = await new_pattern(db_session, w, "sam", name)
        resp = await _send(
            client, w, "for_alex", "PATCH", f"{pattern.id}/", {"name": f"{name}!", "lock_version": pattern.lock_version}
        )
        assert resp.status_code == 200, resp.text
        ids.append(pattern.id)
    await leave(db_session, w.user("alex"), w.home)

    for pattern_id in ids:
        assert await _materialize(db_session, pattern_id) == 0
        assert {e.reason for e in await exceptions_of(db_session, pattern_id)} == {"last_writer_not_permitted"}
    rows = await refusals(db_session, w.user("for_alex"))
    assert sorted((r.resource_type, r.resource_id) for r in rows) == [("recurring_pattern", i) for i in sorted(ids)]
    assert {(r.details["author_id"], r.details["via"]) for r in rows} == {(w.user("sam").id, "last_writer")}


async def test_saves_by_someone_other_than_the_author_are_audited(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    version = (await _stored(db_session, w.pattern_id)).lock_version
    body: dict[str, Any] = {"name": "By agent", "lock_version": version}
    resp = await _send(client, w, "for_alex", "PATCH", f"{w.pattern_id}/", body)
    assert resp.status_code == 200, resp.text
    occurrence = (DTSTART + timedelta(days=3)).isoformat()
    body = {"occurrence_at": occurrence, "payload": {"subject": "Agent text"}}
    resp = await _send(client, w, "for_alex", "POST", f"{w.pattern_id}/override/", body)
    assert resp.status_code in (200, 201), resp.text
    split = {"occurrence_at": (DTSTART + timedelta(days=5)).isoformat(), "new_pattern": pattern_body(w, "Split")}
    resp = await _send(client, w, "for_alex", "POST", f"{w.pattern_id}/split/", split)
    assert resp.status_code == 201, resp.text

    rows = await _audit(db_session, "recurring_pattern_written_by_other", w.user("for_alex").id)
    assert [r.details["action"] for r in rows] == ["update", "override", "split"]
    assert {(r.resource_id, r.details["author_id"], r.details["on_behalf_of"]) for r in rows} == {
        (w.pattern_id, w.user("alex").id, w.user("alex").id)
    }
    assert rows[0].details["fields"] == ["name"]
    assert rows[2].details["new_pattern_id"] == resp.json()["id"]

    # The author's own save is not.
    version = (await _stored(db_session, w.pattern_id)).lock_version
    resp = await _send(client, w, "alex", "PATCH", f"{w.pattern_id}/", {"name": "By alex", "lock_version": version})
    assert resp.status_code == 200, resp.text
    assert await _audit(db_session, "recurring_pattern_written_by_other", w.user("alex").id) == []


async def test_skips_and_deletes_by_someone_other_than_the_author_are_audited(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    occurrence = (DTSTART + timedelta(days=4)).isoformat()
    resp = await _send(client, w, "for_alex", "POST", f"{w.pattern_id}/skip/", {"occurrence_at": occurrence})
    assert resp.status_code in (200, 201), resp.text
    resp = await _send(client, w, "for_alex", "DELETE", f"{w.pattern_id}/")
    assert resp.status_code == 204, resp.text

    rows = await _audit(db_session, "recurring_pattern_written_by_other", w.user("for_alex").id)
    assert [(r.details["action"], r.resource_id) for r in rows] == [("skip", w.pattern_id), ("delete", w.pattern_id)]
    assert rows[0].details["occurrence_at"] == occurrence
    assert {r.details["author_id"] for r in rows} == {w.user("alex").id}


# ---------------------------------------------------------------------------
# A deleted person never matches
# ---------------------------------------------------------------------------


async def test_a_series_stopped_for_a_person_stays_stopped_after_the_person_is_deleted(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    db = db_session
    zoe = UserFactory.build(login="rfu_zoe", status="active")
    db.add(zoe)
    await db.flush()
    agent = ServiceAccountFactory.build(login="rfu_for_zoe", status="active", works_for_id=zoe.id)
    db.add(agent)
    await db.flush()
    for user in (zoe, agent):
        await join(db, user, w.home, w.roles["Planner"])
    await db.commit()
    clear_role_cache(db)
    w.users["zoe"], w.users["for_zoe"] = zoe, agent
    pattern = await new_pattern(db, w, "for_zoe", "For zoe")
    zoe_id = zoe.id

    # The agent is made autonomous: the series stops (it was written for zoe).
    agent.works_for_id = None
    await db.commit()
    assert await _materialize(db, pattern.id) == 0
    assert {e.reason for e in await exceptions_of(db, pattern.id)} == {"on_behalf_of_reassigned"}

    # Zoe is deleted: the pattern keeps her id, which no agent works for.
    await leave(db, zoe, w.home)
    await db.execute(text("DELETE FROM users WHERE id = :id"), {"id": zoe_id})
    await db.commit()
    stored = await _stored(db, pattern.id)
    assert (stored.author_person_id, stored.last_writer_person_id) == (zoe_id, zoe_id)
    assert await _materialize(db, pattern.id, NOW + timedelta(days=1)) == 0
    assert await issues_of(db, pattern.id) == []
    assert {e.reason for e in await exceptions_of(db, pattern.id)} == {"on_behalf_of_reassigned"}
