"""The assignee rule for an agent acting for a person, on every path that names an assignee.

Paths: issue create and update, a recurring pattern's default assignee, its
rotation, an occurrence override, and generation. The rule
(``issue_assignees``) asks the person an agent works for as well as the
agent (``nameable_users.viewers``); the "on behalf of" guard of each write
runs first and refuses a person who cannot reach the project at all.

The rule-level tests use ``issue_assignee_world``, where ``person`` cannot
list the members of ``main`` but its ``agent`` can: every path passes its
actor to these functions, so this is the person's side of every path. The
path tests use ``on_behalf_fields_world`` over REST: ``for_alex`` (its person
is in ``home``) assigns ``mate`` on each path, ``for_priya`` (its person
cannot reach ``home``) is refused on each by the guard, and nothing is
stored. A person who passes the guard reaches the project and so may list
its members (``visible_users_clause``), so behind the guard the person's
view and the agent's agree on who is assignable there.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.services import acting_principal, issue_assignees
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.auth_service import _make_access_token
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.integration import issue_assignee_world as rule_world
from tests.integration import on_behalf_fields_world as fields
from tests.integration.on_behalf_recurring_world import exceptions_of, issues_of

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


# ---------------------------------------------------------------------------
# The rule itself judges the person (behind the guard)
# ---------------------------------------------------------------------------


@pytest.fixture
async def rules(db_session: AsyncSession) -> rule_world.World:
    return await rule_world.build_world(db_session, "AOR")


async def test_the_rule_names_only_users_the_agents_person_may_list(
    db_session: AsyncSession, rules: rule_world.World
) -> None:
    """Default assignee and override (``check_assignee``), rotation (``assignable_ids``): the person's view."""
    w = rules
    agent, mate, bot = w.user("agent"), w.user("mate").id, w.user("bot").id
    # On its own (no principal) the account may name the members of ``main``.
    assert await issue_assignees.assignable_ids(db_session, w.main, {mate, bot}, agent) == {mate, bot}

    with acting_principal.bound(ActingPrincipal(actor_id=agent.id, on_behalf_of_id=w.user("person").id)):
        assert await issue_assignees.assignable_ids(db_session, w.main, {mate, bot}, agent) == set()
        with pytest.raises(AppError) as exc:
            await issue_assignees.check_assignee(db_session, w.main, mate, agent, field="template_assigned_to_id")
    assert exc.value.code == rule_world.REFUSED and exc.value.field == "template_assigned_to_id"


async def test_the_rule_names_users_the_person_may_list(db_session: AsyncSession, rules: rule_world.World) -> None:
    w = rules
    helper, mate = w.user("helper"), w.user("mate").id
    with acting_principal.bound(ActingPrincipal(actor_id=helper.id, on_behalf_of_id=w.user("creator").id)):
        assert await issue_assignees.assignable_ids(db_session, w.main, {mate}, helper) == {mate}
        await issue_assignees.check_assignee(db_session, w.main, mate, helper)


async def test_generation_drops_an_assignee_the_agents_person_may_not_list(
    db_session: AsyncSession, rules: rule_world.World
) -> None:
    """Generation runs under the author's principal (``as_account``): ``assignable_or_none`` asks the person."""
    w = rules
    mate = w.user("mate").id
    with acting_principal.as_account(w.user("agent")):
        assert await issue_assignees.assignable_or_none(db_session, w.main, mate, w.user("agent")) is None
    with acting_principal.as_account(w.user("helper")):
        assert await issue_assignees.assignable_or_none(db_session, w.main, mate, w.user("helper")) == mate
    assert await issue_assignees.assignable_or_none(db_session, w.main, mate, w.user("bot")) == mate


# ---------------------------------------------------------------------------
# Every path, over REST
# ---------------------------------------------------------------------------


@pytest.fixture
async def world(db_session: AsyncSession) -> fields.World:
    return await fields.build_world(db_session, "AOP")


async def _send(client: AsyncClient, w: fields.World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    return await client.request(method, f"/api/v1{url}", json=body, headers={"Authorization": f"Bearer {token}"})


def _patterns(w: fields.World) -> str:
    return f"/projects/{w.home.key}/recurring-patterns/"


def _check(resp: Response, who: str, ok: int, *, existing_issue: bool = False) -> bool:
    """Whether *resp* succeeded (*ok*) for ``for_alex``; for ``for_priya`` it must be the guard's 403.

    An *existing_issue* of ``home`` is hidden from ``for_priya`` like a missing one (404): her person
    cannot see it, and reads bind an agent to its person.
    """
    if who == "for_priya" and existing_issue:
        assert resp.status_code == 404 and resp.json()["errors"][0]["code"] == "not_found", resp.text
        return False
    if who == "for_priya":
        assert resp.status_code == 403, resp.text
        assert resp.json()["errors"][0]["code"] == fields.REFUSED, resp.text
        return False
    assert resp.status_code == ok, resp.text
    return True


WHO = ("for_alex", "for_priya")


@pytest.mark.parametrize("who", WHO)
async def test_issue_create_and_update(
    client: AsyncClient, db_session: AsyncSession, world: fields.World, who: str
) -> None:
    w = world
    mate = w.user("mate").id
    body = fields.issue_body(w, "Assigned", assigned_to_id=mate)
    if _check(await _send(client, w, who, "POST", f"/projects/{w.home.key}/issues/", body), who, 201):
        (issue,) = await fields.issues_titled(db_session, w, "Assigned")
        assert issue.assigned_to_id == mate
    else:
        assert await fields.issues_titled(db_session, w, "Assigned") == []

    issue = await fields.new_issue(db_session, w)
    patch = {"assigned_to_id": mate, "lock_version": issue.lock_version}
    resp = await _send(client, w, who, "PATCH", f"/issues/{issue.display_key}/", patch)
    ok = _check(resp, who, 200, existing_issue=True)
    assert (await fields.stored_issue(db_session, issue.id)).assigned_to_id == (mate if ok else None)


@pytest.mark.parametrize("who", WHO)
async def test_pattern_default_assignee_and_rotation_on_create(
    client: AsyncClient, db_session: AsyncSession, world: fields.World, who: str
) -> None:
    w = world
    mate, alex = w.user("mate").id, w.user("alex").id
    body = fields.pattern_body(
        w, "Assigned series", template_assigned_to_id=mate, assignee_rotation={"user_ids": [mate, alex]}
    )
    resp = await _send(client, w, who, "POST", _patterns(w), body)
    if _check(resp, who, 201):
        row = await fields.stored_pattern(db_session, resp.json()["id"])
        assert row.template_assigned_to_id == mate and row.assignee_rotation["user_ids"] == [mate, alex]
    else:
        assert await fields.pattern_count(db_session, w) == 0


@pytest.mark.parametrize("who", WHO)
async def test_pattern_default_assignee_and_rotation_on_update(
    client: AsyncClient, db_session: AsyncSession, world: fields.World, who: str
) -> None:
    w = world
    mate, alex = w.user("mate").id, w.user("alex").id
    pattern = await fields.new_pattern(db_session, w, "alex", "Daily check")
    body = {
        "template_assigned_to_id": mate,
        "assignee_rotation": {"user_ids": [alex, mate]},
        "lock_version": pattern.lock_version,
    }
    ok = _check(await _send(client, w, who, "PATCH", f"{_patterns(w)}{pattern.id}/", body), who, 200)
    row = await fields.stored_pattern(db_session, pattern.id)
    if ok:
        assert row.template_assigned_to_id == mate and row.assignee_rotation["user_ids"] == [alex, mate]
    else:
        assert row.template_assigned_to_id is None and not row.assignee_rotation


@pytest.mark.parametrize("who", WHO)
async def test_occurrence_override_assignee(
    client: AsyncClient, db_session: AsyncSession, world: fields.World, who: str
) -> None:
    w = world
    pattern = await fields.new_pattern(db_session, w, "alex", "Daily check")
    body = {"occurrence_at": fields.DTSTART.isoformat(), "payload": {"assigned_to_id": w.user("mate").id}}
    ok = _check(await _send(client, w, who, "POST", f"{_patterns(w)}{pattern.id}/override/", body), who, 200)
    overrides = await exceptions_of(db_session, pattern.id)
    if ok:
        assert [e.override_payload for e in overrides] == [{"assigned_to_id": w.user("mate").id}]
    else:
        assert overrides == []


@pytest.mark.parametrize(("author", "kept"), [("for_alex", True), ("loner", True), ("for_priya", False)])
async def test_generation_of_an_agents_pattern_assigns_only_where_its_person_may(
    db_session: AsyncSession, world: fields.World, author: str, kept: bool
) -> None:
    """``for_priya``'s person cannot reach ``home``: the run creates nothing (the guard), so nobody is assigned."""
    w = world
    pattern = await fields.new_pattern(
        db_session, w, author, "Assigned series", template_assigned_to_id=w.user("mate").id
    )
    now = fields.DTSTART + timedelta(hours=1)
    created = await RecurringPatternService().materialize(db_session, pattern, now)
    await db_session.commit()
    issues = await issues_of(db_session, pattern.id)
    assert len(created) == len(issues) and bool(issues) is kept
    assert {i.assigned_to_id for i in issues} == ({w.user("mate").id} if kept else set())
