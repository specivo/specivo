"""An edit of a decision's deciders keeps the deciders the editor may not see.

``build_setup`` gives decision ``by_person`` the stranger (a user only in the
hidden project) as a decider; here it also gets the name "Nok Sriwan" before
the stranger and ``manager`` after. ``recorder`` is restricted to the members
of their projects (``restrict_recorder``), so the stranger is hidden from them
and from ``agent_for_recorder``. Their edits change only the visible deciders;
the stranger stays in place, and an edit that leaves the visible part alone
records no change. ``admin`` sees everyone and can remove anyone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision, DecisionDecider
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.decision import MAX_DECIDERS
from specivo.services.security_audit_service import AuditEvent
from tests.factories.user import UserFactory
from tests.integration.decision_world import World, call
from tests.integration.meeting_world import join
from tests.integration.test_decision_pages import get, page_url, post_form
from tests.integration.test_provenance_names_directory import build_setup, restrict_recorder

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PREFIX = "DKH"
HIDDEN = {"login": None, "display_name": None, "name": None, "hidden": True}


@dataclass
class Case:
    world: World
    stranger: User
    decision: Decision


@pytest.fixture
async def case(db_session: AsyncSession) -> Case:
    setup = await build_setup(db_session, PREFIX)
    decision = setup.by_person
    stored = await db_session.scalar(select(DecisionDecider).where(DecisionDecider.decision_id == decision.id))
    assert stored is not None
    stored.position = 1
    db_session.add(DecisionDecider(decision_id=decision.id, name="Nok Sriwan", position=0))
    db_session.add(DecisionDecider(decision_id=decision.id, user_id=setup.world.user("manager").id, position=2))
    await db_session.commit()
    await restrict_recorder(db_session, setup.world)
    return Case(setup.world, setup.stranger, decision)


async def _stored(db: AsyncSession, decision: Decision) -> list[tuple[int | None, str | None]]:
    rows = await db.execute(
        select(DecisionDecider.user_id, DecisionDecider.name)
        .where(DecisionDecider.decision_id == decision.id)
        .order_by(DecisionDecider.position)
    )
    return [(user_id, name) for user_id, name in rows]


async def _changes(db: AsyncSession, decision: Decision) -> list[list[str]]:
    rows = await db.scalars(
        select(SecurityAuditLog.details)
        .where(
            SecurityAuditLog.event_type == str(AuditEvent.DECISION_UPDATED),
            SecurityAuditLog.resource_id == decision.id,
        )
        .order_by(SecurityAuditLog.id)
    )
    return [details["changed"] for details in rows]


async def _patch(client: AsyncClient, c: Case, who: str, deciders: list[dict[str, str]]) -> dict:
    url = f"{c.world.base}{c.decision.number}/"
    current = await call(client, c.world, who, "GET", url)
    assert current.status_code == 200, current.text
    body = {"lock_version": current.json()["lock_version"], "deciders": deciders}
    resp = await call(client, c.world, who, "PATCH", url, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize("who", ["recorder", "agent_for_recorder"])
async def test_a_restricted_editor_keeps_the_hidden_decider(
    client: AsyncClient, case: Case, db_session: AsyncSession, who: str
) -> None:
    out = await _patch(client, case, who, [{"name": "Board of advisers"}, {"login": "dkh_reader"}])
    assert out["deciders"][0] == {"login": None, "display_name": None, "name": "Board of advisers", "hidden": False}
    assert out["deciders"][1] == HIDDEN
    assert out["deciders"][2]["login"] == "dkh_reader"
    assert "dkh_stranger" not in str(out)
    reader = case.world.user("reader").id
    assert await _stored(db_session, case.decision) == [
        (None, "Board of advisers"),
        (case.stranger.id, None),
        (reader, None),
    ]
    assert await _changes(db_session, case.decision) == [["deciders"]]


async def test_an_empty_list_from_a_restricted_editor_keeps_only_the_hidden_decider(
    client: AsyncClient, case: Case, db_session: AsyncSession
) -> None:
    out = await _patch(client, case, "recorder", [])
    assert out["deciders"] == [HIDDEN]
    assert await _stored(db_session, case.decision) == [(case.stranger.id, None)]


async def test_resending_the_visible_deciders_records_no_change(
    client: AsyncClient, case: Case, db_session: AsyncSession
) -> None:
    before = await _stored(db_session, case.decision)
    out = await _patch(client, case, "recorder", [{"name": "Nok Sriwan"}, {"login": "dkh_manager"}])
    assert out["deciders"][1] == HIDDEN
    assert await _stored(db_session, case.decision) == before
    assert await _changes(db_session, case.decision) == []


async def test_a_restricted_editor_cannot_name_the_hidden_user(client: AsyncClient, case: Case) -> None:
    url = f"{case.world.base}{case.decision.number}/"
    lock = (await call(client, case.world, "recorder", "GET", url)).json()["lock_version"]
    body = {"lock_version": lock, "deciders": [{"login": "dkh_stranger"}]}
    resp = await call(client, case.world, "recorder", "PATCH", url, json=body)
    assert resp.status_code == 422
    assert "dkh_stranger" in resp.text  # The login the editor typed, answered like any unknown one.


async def test_an_admin_can_remove_any_decider(client: AsyncClient, case: Case, db_session: AsyncSession) -> None:
    out = await _patch(client, case, "admin", [{"login": "dkh_manager"}])
    assert [d["login"] for d in out["deciders"]] == ["dkh_manager"]
    assert await _stored(db_session, case.decision) == [(case.world.user("manager").id, None)]
    assert await _changes(db_session, case.decision) == [["deciders"]]


async def test_the_edit_form_counts_the_hidden_deciders_and_keeps_them(
    client: AsyncClient, case: Case, db_session: AsyncSession
) -> None:
    w, decision = case.world, case.decision
    form = (await get(client, w, "recorder", page_url(w, decision.number, "edit/"))).text
    assert "dkh_stranger" not in form and "DKH Stranger" not in form
    hint = re.search(r'data-testid="decision-deciders-hidden">([^<]*)<', form)
    assert hint is not None and "1 person you cannot see" in hint.group(1)
    shown = re.search(r'name="deciders"[^>]*value="([^"]*)"', form)
    lock = re.search(r'name="lock_version" value="(\d+)"', form)
    assert shown is not None and lock is not None
    assert shown.group(1) == "Nok Sriwan, dkh_manager"
    saved = await post_form(
        client,
        w,
        "recorder",
        page_url(w, decision.number, "edit/"),
        {
            "title": decision.title,
            "statement": decision.statement,
            "status": decision.status,
            "needs_implementation": "1",
            "lock_version": lock.group(1),
            "deciders": "dkh_manager, Treasurer",
            "deciders_was": shown.group(1),
        },
    )
    assert saved.status_code == 303, saved.text
    manager = w.user("manager").id
    assert await _stored(db_session, decision) == [(manager, None), (case.stranger.id, None), (None, "Treasurer")]
    assert await _changes(db_session, decision) == [["deciders"]]


async def test_the_edit_form_shows_no_count_to_an_editor_who_sees_everyone(client: AsyncClient, case: Case) -> None:
    w = case.world
    form = (await get(client, w, "admin", page_url(w, case.decision.number, "edit/"))).text
    assert 'data-testid="decision-deciders-hidden"' not in form
    assert "dkh_stranger" in form


async def test_removing_a_visible_decider_keeps_the_hidden_one_in_its_place(
    client: AsyncClient, case: Case, db_session: AsyncSession
) -> None:
    """Stored: Nok Sriwan, the stranger, manager; sent: manager only. The visible slots fill in order."""
    await _patch(client, case, "recorder", [{"login": "dkh_manager"}])
    manager = case.world.user("manager").id
    assert await _stored(db_session, case.decision) == [(manager, None), (case.stranger.id, None)]


async def test_hidden_deciders_count_towards_the_limit(client: AsyncClient, case: Case) -> None:
    url = f"{case.world.base}{case.decision.number}/"
    lock = (await call(client, case.world, "recorder", "GET", url)).json()["lock_version"]
    names = [{"name": f"Member {n}"} for n in range(MAX_DECIDERS)]
    resp = await call(client, case.world, "recorder", "PATCH", url, json={"lock_version": lock, "deciders": names})
    assert resp.status_code == 422, resp.text
    assert "people you cannot see" in resp.text


async def test_the_edit_form_counts_several_hidden_deciders(
    client: AsyncClient, case: Case, db_session: AsyncSession
) -> None:
    w = case.world
    second = UserFactory.build(login="dkh_stranger_two", display_name="DKH Stranger Two", status="active")
    db_session.add(second)
    await db_session.flush()
    role = await db_session.scalar(select(Role).where(Role.name == "DKH Manager"))
    assert role is not None
    await join(db_session, second, w.hidden, role)
    db_session.add(DecisionDecider(decision_id=case.decision.id, user_id=second.id, position=3))
    await db_session.commit()
    form = (await get(client, w, "recorder", page_url(w, case.decision.number, "edit/"))).text
    assert "dkh_stranger" not in form
    hint = re.search(r'data-testid="decision-deciders-hidden">([^<]*)<', form)
    assert hint is not None and "2 people you cannot see" in hint.group(1)
