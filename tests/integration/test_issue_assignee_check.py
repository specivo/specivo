"""Who an issue may be assigned to, over REST, in a bulk edit and in the service (world: ``issue_assignee_world``).

``IssueService.create`` and ``update`` accept an assignee only when the user
is an active member of the issue's project who may be assigned there
(``ProjectService.assignable_users_clause``) and whom the actor, and the
person an agent works for, may list (``nameable_users``). Every refusal is a
422 with one code and one message, whether the user does not exist, is no
member, is inactive or may not be listed, and nothing is stored. Keeping an
assignee who has since become inactive is not a change and is not checked.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.watcher import Watcher
from specivo.schemas.issue import IssueCreate, IssueUpdate
from specivo.schemas.recurring_pattern import RecurringPatternCreate, RecurringPatternUpdate
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.services.watcher_service import WatcherService
from tests.factories.recurring_pattern import RecurringPatternFactory
from tests.integration.issue_assignee_world import (
    MISSING_USER_ID,
    REFUSED,
    World,
    build_world,
    deactivate,
    issue_count,
    stored,
    watcher_ids,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "IAC")


def _auth(w: World, who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(w.user(who), get_settings())}"}


async def _create(client: AsyncClient, w: World, who: str, assignee: int | None, subject: str = "Fix") -> Response:
    body: dict[str, Any] = {"tracker_id": w.tracker.id, "subject": subject, "project_key": w.main.key}
    if assignee is not None:
        body["assigned_to_id"] = assignee
    return await client.post(f"/api/v1/projects/{w.main.key}/issues/", json=body, headers=_auth(w, who))


async def _issue(db: AsyncSession, w: World, assignee: str | None = None) -> int:
    issue = await IssueService().create(
        db,
        w.main,
        IssueCreate(
            project_key=w.main.key,
            tracker_id=w.tracker.id,
            subject="Existing",
            assigned_to_id=w.user(assignee).id if assignee else None,
        ),
        w.user("creator"),
    )
    await db.commit()
    return issue.id


def _refusal(resp: Response) -> dict[str, Any]:
    assert resp.status_code == 422, resp.text
    (error,) = resp.json()["errors"]
    assert error["code"] == REFUSED
    assert error["field"] == "assigned_to_id"
    return error


# ---------------------------------------------------------------------------
# Create over REST
# ---------------------------------------------------------------------------


async def test_create_refuses_every_unassignable_user_with_one_answer(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    targets = {
        "no such user": MISSING_USER_ID,
        "listable non-member": w.user("colleague").id,
        "unlistable user": w.user("stranger").id,
        "inactive member": w.user("idle").id,
        "member through a group only": w.user("grouped").id,
    }
    answers = {}
    for label, user_id in targets.items():
        answers[label] = _refusal(await _create(client, w, "creator", user_id))
    # Nothing tells the reasons apart.
    assert len({repr(sorted(a.items())) for a in answers.values()}) == 1
    assert await issue_count(db_session, w.main) == 0


async def test_create_assigns_an_active_member_who_then_watches(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _create(client, w, "creator", w.user("mate").id)
    assert resp.status_code == 201, resp.text
    issue = await stored(db_session, resp.json()["id"])
    assert issue.assigned_to_id == w.user("mate").id
    assert w.user("mate").id in await watcher_ids(db_session, issue.id)


async def test_create_assigns_a_service_account_that_is_a_member(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _create(client, w, "creator", w.user("bot").id)
    assert resp.status_code == 201, resp.text
    issue = await stored(db_session, resp.json()["id"])
    assert issue.assigned_to_id == w.user("bot").id


async def test_a_refused_assignee_never_becomes_a_watcher(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    _refusal(await _create(client, w, "creator", w.user("stranger").id))
    assert await issue_count(db_session, w.main) == 0
    assert await db_session.scalar(select(Watcher.id).where(Watcher.user_id == w.user("stranger").id)) is None


# ---------------------------------------------------------------------------
# Update over REST
# ---------------------------------------------------------------------------


async def _patch(client: AsyncClient, w: World, db: AsyncSession, issue_id: int, **fields: Any) -> Response:
    current = await stored(db, issue_id)
    ref = f"{w.main.key}-{current.sequence_number}"
    return await client.patch(
        f"/api/v1/issues/{ref}/",
        json={"lock_version": current.lock_version, **fields},
        headers=_auth(w, "creator"),
    )


async def test_update_refuses_to_change_to_an_unassignable_user(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id = await _issue(db_session, w, "mate")
    for target in ("colleague", "stranger", "idle"):
        _refusal(await _patch(client, w, db_session, issue_id, assigned_to_id=w.user(target).id))
    _refusal(await _patch(client, w, db_session, issue_id, assigned_to_id=MISSING_USER_ID))
    issue = await stored(db_session, issue_id)
    assert issue.assigned_to_id == w.user("mate").id
    assert w.user("stranger").id not in await watcher_ids(db_session, issue_id)


async def test_update_keeps_an_assignee_who_became_inactive(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id = await _issue(db_session, w, "mate")
    await deactivate(db_session, w.user("mate"))
    # The edit form sends the unchanged assignee back with the other fields.
    resp = await _patch(client, w, db_session, issue_id, subject="Renamed", assigned_to_id=w.user("mate").id)
    assert resp.status_code == 200, resp.text
    issue = await stored(db_session, issue_id)
    assert issue.subject == "Renamed"
    assert issue.assigned_to_id == w.user("mate").id


async def test_update_changes_to_a_service_account_member(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id = await _issue(db_session, w, "mate")
    resp = await _patch(client, w, db_session, issue_id, assigned_to_id=w.user("bot").id)
    assert resp.status_code == 200, resp.text
    issue = await stored(db_session, issue_id)
    assert issue.assigned_to_id == w.user("bot").id
    assert w.user("bot").id in await watcher_ids(db_session, issue_id)


# ---------------------------------------------------------------------------
# Bulk edit
# ---------------------------------------------------------------------------


async def test_bulk_edit_refuses_an_unassignable_user_for_every_issue(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    ids = [await _issue(db_session, w, "mate"), await _issue(db_session, w)]
    resp = await client.post(
        "/api/v1/issues/bulk-update/",
        json={"issue_ids": ids, "updates": {"assigned_to_id": w.user("stranger").id}},
        headers=_auth(w, "creator"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["succeeded"] == []
    assert sorted(item["id"] for item in body["failed"]) == sorted(ids)
    assert {item["error"]["code"] for item in body["failed"]} == {REFUSED}
    assert (await stored(db_session, ids[0])).assigned_to_id == w.user("mate").id
    assert (await stored(db_session, ids[1])).assigned_to_id is None


async def test_bulk_edit_assigns_an_active_member(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    ids = [await _issue(db_session, w), await _issue(db_session, w)]
    resp = await client.post(
        "/api/v1/issues/bulk-update/",
        json={"issue_ids": ids, "updates": {"assigned_to_id": w.user("mate").id}},
        headers=_auth(w, "creator"),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["failed"] == []
    for issue_id in ids:
        assert (await stored(db_session, issue_id)).assigned_to_id == w.user("mate").id


# ---------------------------------------------------------------------------
# Agents, in the service
# ---------------------------------------------------------------------------


async def test_an_agent_whose_person_cannot_reach_the_project_may_not_create_an_assigned_issue(
    db_session: AsyncSession, world: World
) -> None:
    """Refused by the "on behalf of" guard before the assignee check.

    A person who may write in ``main`` can list its members, so the person's
    side of the assignee check (``nameable_users``) stays as a second line
    only; the guard is what refuses here.
    """
    w = world
    agent, person = w.user("agent"), w.user("person")
    with acting_principal.bound(ActingPrincipal(actor_id=agent.id, on_behalf_of_id=person.id)):
        with pytest.raises(AppError) as exc:
            await IssueService().create(
                db_session,
                w.main,
                IssueCreate(
                    project_key=w.main.key, tracker_id=w.tracker.id, subject="Agent", assigned_to_id=w.user("mate").id
                ),
                agent,
            )
    assert exc.value.code == acting_principal.CODE_NOT_PERMITTED and exc.value.status_code == 403
    assert await issue_count(db_session, w.main) == 0


async def test_an_agent_may_assign_someone_its_person_can_list(db_session: AsyncSession, world: World) -> None:
    w = world
    helper, creator = w.user("helper"), w.user("creator")
    with acting_principal.bound(ActingPrincipal(actor_id=helper.id, on_behalf_of_id=creator.id)):
        issue = await IssueService().create(
            db_session,
            w.main,
            IssueCreate(
                project_key=w.main.key, tracker_id=w.tracker.id, subject="Agent", assigned_to_id=w.user("mate").id
            ),
            helper,
        )
        await db_session.commit()
    assert (await stored(db_session, issue.id)).assigned_to_id == w.user("mate").id


async def test_an_agent_whose_person_cannot_reach_the_project_may_not_change_the_assignee(
    db_session: AsyncSession, world: World
) -> None:
    """Refused by the "on behalf of" guard, before the assignee check: the person cannot reach ``main``."""
    w = world
    issue_id = await _issue(db_session, w)
    agent, person = w.user("agent"), w.user("person")
    issue = await stored(db_session, issue_id)
    with acting_principal.bound(ActingPrincipal(actor_id=agent.id, on_behalf_of_id=person.id)):
        with pytest.raises(AppError) as exc:
            await IssueService().update(
                db_session,
                issue,
                IssueUpdate(assigned_to_id=w.user("mate").id, lock_version=issue.lock_version),
                agent,
            )
    assert exc.value.code == acting_principal.CODE_NOT_PERMITTED
    assert (await stored(db_session, issue_id)).assigned_to_id is None


async def test_the_service_itself_refuses_a_non_member(db_session: AsyncSession, world: World) -> None:
    """The check is in ``IssueService.create``, not in a route: every caller of the service gets it."""
    w = world
    with pytest.raises(AppError) as exc:
        await IssueService().create(
            db_session,
            w.main,
            IssueCreate(
                project_key=w.main.key, tracker_id=w.tracker.id, subject="X", assigned_to_id=w.user("colleague").id
            ),
            w.user("creator"),
        )
    assert exc.value.code == REFUSED
    assert await issue_count(db_session, w.main) == 0


# ---------------------------------------------------------------------------
# Recurring tasks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("assignee", "kept"), [("mate", True), ("idle", False), ("stranger", False)])
async def test_a_series_keeps_running_unassigned_when_its_assignee_may_not_be_assigned(
    db_session: AsyncSession, world: World, assignee: str, kept: bool
) -> None:
    w = world
    pattern = RecurringPatternFactory.build(
        project_id=w.main.id,
        author_id=w.user("creator").id,
        template_tracker_id=w.tracker.id,
        template_status_id=w.status.id,
        template_assigned_to_id=w.user(assignee).id,
        freq="daily",
        dtstart=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
    )
    db_session.add(pattern)
    await db_session.commit()

    created = await RecurringPatternService().materialize(db_session, pattern, datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    await db_session.commit()

    assert created
    for issue in created:
        row = await stored(db_session, issue.id)
        assert row.assigned_to_id == (w.user(assignee).id if kept else None)


# ---------------------------------------------------------------------------
# Review follow-ups: re-watching, bulk across projects, move, pattern saves
# ---------------------------------------------------------------------------


async def test_resending_the_unchanged_assignee_does_not_rewatch(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id = await _issue(db_session, w, "mate")
    await WatcherService().unwatch(db_session, await stored(db_session, issue_id), w.user("mate"))
    await db_session.commit()
    resp = await _patch(client, w, db_session, issue_id, subject="Again", assigned_to_id=w.user("mate").id)
    assert resp.status_code == 200, resp.text
    assert w.user("mate").id not in await watcher_ids(db_session, issue_id)


async def test_bulk_edit_across_projects_assigns_only_where_the_user_is_a_member(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    in_main = await _issue(db_session, w)
    in_side = (
        await IssueService().create(
            db_session,
            w.projects["side"],
            IssueCreate(project_key=w.projects["side"].key, tracker_id=w.tracker.id, subject="Side"),
            w.user("creator"),
        )
    ).id
    await db_session.commit()
    resp = await client.post(
        "/api/v1/issues/bulk-update/",
        json={"issue_ids": [in_main, in_side], "updates": {"assigned_to_id": w.user("mate").id}},
        headers=_auth(w, "creator"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [item["id"] for item in body["succeeded"]] == [in_main]
    assert [(item["id"], item["error"]["code"]) for item in body["failed"]] == [(in_side, REFUSED)]
    assert (await stored(db_session, in_main)).assigned_to_id == w.user("mate").id
    assert (await stored(db_session, in_side)).assigned_to_id is None


@pytest.mark.parametrize(("assignee", "kept"), [("mate", False), ("creator", True)])
async def test_a_move_keeps_the_assignee_only_where_they_may_be_assigned(
    db_session: AsyncSession, world: World, assignee: str, kept: bool
) -> None:
    w = world
    issue = await stored(db_session, await _issue(db_session, w, assignee))
    await IssueService().move(db_session, issue, w.projects["side"], w.user("creator"))
    await db_session.commit()
    row = await stored(db_session, issue.id)
    assert row.project_id == w.projects["side"].id
    assert row.assigned_to_id == (w.user(assignee).id if kept else None)


def _pattern(w: World, **fields: Any) -> RecurringPatternCreate:
    return RecurringPatternCreate(
        name="Weekly check",
        template_tracker_id=w.tracker.id,
        template_subject="Weekly check",
        freq="weekly",
        dtstart=datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
        timezone="Asia/Bangkok",
        **fields,
    )


@pytest.mark.parametrize("target", ["stranger", "idle", "grouped"])
async def test_a_pattern_refuses_a_default_assignee_who_may_not_be_assigned(
    db_session: AsyncSession, world: World, target: str
) -> None:
    w = world
    with pytest.raises(AppError) as exc:
        await RecurringPatternService().create(
            db_session, w.main, _pattern(w, template_assigned_to_id=w.user(target).id), w.user("creator")
        )
    assert exc.value.code == REFUSED and exc.value.field == "template_assigned_to_id"
    assert await db_session.scalar(select(RecurringPattern.id).where(RecurringPattern.project_id == w.main.id)) is None


async def test_a_pattern_keeps_only_assignable_people_in_its_rotation(db_session: AsyncSession, world: World) -> None:
    w = world
    roster = [w.user(n).id for n in ("idle", "mate", "grouped", "stranger", "bot", "mate")]
    service = RecurringPatternService()
    pattern = await service.create(
        db_session, w.main, _pattern(w, assignee_rotation={"user_ids": roster}), w.user("creator")
    )
    await db_session.commit()
    row = await db_session.scalar(
        select(RecurringPattern).where(RecurringPattern.id == pattern.id).execution_options(populate_existing=True)
    )
    assert row is not None
    assert row.assignee_rotation["user_ids"] == [w.user("mate").id, w.user("bot").id]

    await service.update(
        db_session,
        row,
        RecurringPatternUpdate(
            lock_version=row.lock_version, assignee_rotation={"user_ids": [w.user("colleague").id, w.user("bot").id]}
        ),
        w.user("creator"),
    )
    await db_session.commit()
    row = await db_session.scalar(
        select(RecurringPattern).where(RecurringPattern.id == pattern.id).execution_options(populate_existing=True)
    )
    assert row is not None
    assert row.assignee_rotation["user_ids"] == [w.user("bot").id]
