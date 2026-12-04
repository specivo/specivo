"""Time entry edits and deletions over REST by an agent acting for a person (world: ``on_behalf_time_world``).

An agent never exceeds the person it acts for: ``TimeEntryService.update``
and ``delete`` refuse a service account whose person could not make the
change themselves (``agent_write_guard.time_entry_edit``), with 403
``on_behalf_of_not_permitted``, an audit row, and the entry unchanged.
Every agent of the world holds ``manage_time_entries`` itself, so each
refusal is the person's. The person's own entries and the entries the agent
logged count as the person's own (``log_time``); anybody else's need
``manage_time_entries``; the person must see the entry's issue either way.
An agent for a person who may works, an autonomous agent keeps its own
rights, and people signed in are not affected.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from tests.integration.on_behalf_time_world import INACTIVE, REFUSED, World, build_world, new_entry, stored_entry
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Agents whose person may not change somebody else's entry: no ``manage_time_entries``,
#: no ``log_time``, cannot see ``seed``, outside the project.
BARRED_FOR_OTHERS = ("for_leo", "for_vic", "for_oli", "for_pat")
#: Agents whose person may not change even the agent's own entry.
BARRED_FOR_OWN = ("for_vic", "for_oli", "for_pat")
#: Agents that keep working on anybody's entry: one for a manager, one for nobody.
ALLOWED = ("for_mia", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBT")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    headers = {"Authorization": f"Bearer {token}"}
    return await client.request(method, f"/api/v1{url}", json=body, headers=headers)


async def _patch(client: AsyncClient, w: World, who: str, entry_id: int, body: Any = None) -> Response:
    return await _send(client, w, who, "PATCH", f"/time-entries/{entry_id}/", body or {"hours": "5.5"})


async def _delete(client: AsyncClient, w: World, who: str, entry_id: int) -> Response:
    return await _send(client, w, who, "DELETE", f"/time-entries/{entry_id}/")


def _refused(resp: Response, code: str = REFUSED) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == code, resp.text
    assert "Seed" not in resp.text


async def _unchanged(db: AsyncSession, entry_id: int) -> None:
    entry = await stored_entry(db, entry_id)
    assert entry is not None
    assert entry.hours == Decimal("1.00")


async def _audited(db: AsyncSession, w: World, who: str, reason: str = REFUSED) -> None:
    rows = await refusals(db, w.user(who))
    assert rows, "the refusal was not audited"
    assert {row.details["reason"] for row in rows} == {reason}
    assert {row.details["on_behalf_of"] for row in rows} == {w.user(who.removeprefix("for_")).id}


# ---------------------------------------------------------------------------
# Somebody else's entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED_FOR_OTHERS)
async def test_editing_someone_elses_entry_is_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, "mia")
    _refused(await _patch(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    _refused(await _delete(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    await _audited(db_session, w, who)


@pytest.mark.parametrize("who", ALLOWED)
async def test_editing_someone_elses_entry_works_for_an_agent_of_a_manager_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, "leo")
    resp = await _patch(client, w, who, entry_id)
    assert resp.status_code == 200, resp.text
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None and entry.hours == Decimal("5.50")
    assert (await _delete(client, w, who, entry_id)).status_code == 204
    assert await stored_entry(db_session, entry_id) is None
    assert await refusals(db_session, w.user(who)) == []


async def test_an_entry_of_another_agent_of_the_same_person_counts_as_someone_elses(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Leo may not edit the entries of other accounts, so neither may his agent, whoever they work for."""
    w = world
    entry_id = await new_entry(db_session, w, "loner")
    _refused(await _patch(client, w, "for_leo", entry_id))
    await _unchanged(db_session, entry_id)


# ---------------------------------------------------------------------------
# The agent's own entry and the person's own entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED_FOR_OWN)
async def test_editing_the_agents_own_entry_is_refused_when_the_person_may_not_log_or_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, who)
    _refused(await _patch(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    _refused(await _delete(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    await _audited(db_session, w, who)


@pytest.mark.parametrize("owner", ["for_leo", "leo"])
async def test_an_agent_for_a_person_who_logs_time_may_change_its_own_and_the_persons_entries(
    client: AsyncClient, db_session: AsyncSession, world: World, owner: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, owner)
    assert (await _patch(client, w, "for_leo", entry_id)).status_code == 200
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None and entry.hours == Decimal("5.50")
    assert (await _delete(client, w, "for_leo", entry_id)).status_code == 204
    assert await stored_entry(db_session, entry_id) is None
    assert await refusals(db_session, w.user("for_leo")) == []


# ---------------------------------------------------------------------------
# Moving, an inactive person, people
# ---------------------------------------------------------------------------


async def test_an_edit_never_moves_an_entry_to_another_issue(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The API has no move: an ``issue_id`` in the body is ignored, so no target issue needs checking."""
    w = world
    entry_id = await new_entry(db_session, w, "for_mia")
    resp = await _patch(client, w, "for_mia", entry_id, {"hours": "2", "issue_id": w.other_id})
    assert resp.status_code == 200, resp.text
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None and entry.issue_id == w.seed_id and entry.hours == Decimal("2.00")


async def test_an_agent_whose_person_is_inactive_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    own_id = await new_entry(db_session, w, "for_ina")
    others_id = await new_entry(db_session, w, "mia")
    w.user("ina").status = "deactivated"
    await db_session.commit()
    for entry_id in (own_id, others_id):
        _refused(await _patch(client, w, "for_ina", entry_id), INACTIVE)
        _refused(await _delete(client, w, "for_ina", entry_id), INACTIVE)
        await _unchanged(db_session, entry_id)
    await _audited(db_session, w, "for_ina", INACTIVE)


async def test_people_signed_in_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Leo edits his own entry only; Mia edits anybody's; neither gets the agents' refusal."""
    w = world
    mias = await new_entry(db_session, w, "mia")
    leos = await new_entry(db_session, w, "leo")
    resp = await _patch(client, w, "leo", mias)
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] != REFUSED, resp.text
    await _unchanged(db_session, mias)
    assert (await _patch(client, w, "leo", leos)).status_code == 200
    assert (await _patch(client, w, "mia", leos, {"hours": "3"})).status_code == 200
    assert (await _delete(client, w, "mia", leos)).status_code == 204
    assert await stored_entry(db_session, leos) is None
    assert await refusals(db_session, w.user("leo")) == []
    assert await refusals(db_session, w.user("mia")) == []
