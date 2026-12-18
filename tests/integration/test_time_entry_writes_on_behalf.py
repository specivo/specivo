"""Time entry edits and deletions over REST by an agent acting for a person (world: ``on_behalf_time_world``).

An agent never exceeds the person it acts for: ``TimeEntryService.update``
and ``delete`` refuse a service account whose person could not make the
change themselves (``agent_write_guard.time_entry_edit``), with 403
``on_behalf_of_not_permitted``, an audit row, and the entry unchanged.
Every agent of the world holds ``manage_time_entries`` itself (one is even an
administrator), so each refusal is the person's. The person's own entries and
the entries the agent logged count as the person's own (``log_time``);
anybody else's need ``manage_time_entries``. The person must be able to open
the entry (time entry visibility, and its issue), or for the agent's own
entries see the issue. An agent for a person who may works, an autonomous
agent keeps its own rights, and people signed in are not affected.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.on_behalf_time_world import INACTIVE, REFUSED, World, build_world, new_entry, stored_entry
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MANAGE = "manage_time_entries"
LOG = "log_time"
#: Agents whose person may not change somebody else's entry: no ``manage_time_entries``,
#: no ``log_time``, cannot see ``seed``, outside the project, reads only her own entries,
#: reads no entries; and an administrator account whose person may not.
BARRED_FOR_OTHERS = ("for_leo", "for_vic", "for_oli", "for_pat", "for_sue", "for_nov", "root_for_vic")
#: Agents whose person may not change even the agent's own entry.
BARRED_FOR_OWN = ("for_vic", "for_oli", "for_pat", "root_for_vic")
#: Agents that keep working on anybody's entry: for a manager, for an administrator, for nobody.
ALLOWED = ("for_mia", "for_ada", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBT")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    headers = {"Authorization": f"Bearer {token}"}
    return await client.request(method, f"/api/v1{url}", json=body, headers=headers)


async def _patch(client: AsyncClient, w: World, who: str, entry_id: int, body: Any = None) -> Response:
    return await _send(client, w, who, "PATCH", f"/time-entries/{entry_id}/", body or {"hours": "5.5", "comments": "X"})


async def _delete(client: AsyncClient, w: World, who: str, entry_id: int) -> Response:
    return await _send(client, w, who, "DELETE", f"/time-entries/{entry_id}/")


#: Agents whose person cannot read Mia's entry on ``seed`` (cannot see the issue, outside the project,
#: reads only her own time, reads no time): it is hidden from them like a missing entry (404).
HIDDEN_FROM = frozenset({"for_oli", "for_pat", "for_sue", "for_nov"})


def _hidden(resp: Response) -> None:
    assert resp.status_code == 404 and resp.json()["errors"][0]["code"] == "not_found", resp.text
    assert "Seed" not in resp.text


def _refused(resp: Response, code: str = REFUSED) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == code, resp.text
    assert "Seed" not in resp.text


async def _unchanged(db: AsyncSession, entry_id: int) -> None:
    entry = await stored_entry(db, entry_id)
    assert entry is not None
    assert entry.hours == Decimal("1.00") and entry.comments is None


async def _changed_then_deleted(client: AsyncClient, db: AsyncSession, w: World, who: str, entry_id: int) -> None:
    resp = await _patch(client, w, who, entry_id)
    assert resp.status_code == 200, resp.text
    entry = await stored_entry(db, entry_id)
    assert entry is not None and entry.hours == Decimal("5.50") and entry.comments == "X"
    assert (await _delete(client, w, who, entry_id)).status_code == 204
    assert await stored_entry(db, entry_id) is None
    assert await refusals(db, w.user(who)) == []


async def _audited(db: AsyncSession, w: World, who: str, reason: str = REFUSED, permission: str | None = None) -> None:
    rows = await refusals(db, w.user(who))
    assert rows, "the refusal was not audited"
    assert {row.details["reason"] for row in rows} == {reason}
    assert {row.details["on_behalf_of"] for row in rows} == {w.user(who).works_for_id}
    if permission is not None:
        assert {row.permission for row in rows} == {permission}


# ---------------------------------------------------------------------------
# Somebody else's entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED_FOR_OTHERS)
async def test_editing_someone_elses_entry_is_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, "mia")
    stop = _hidden if who in HIDDEN_FROM else _refused
    stop(await _patch(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    stop(await _delete(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    if who not in HIDDEN_FROM:
        await _audited(db_session, w, who, permission=MANAGE)


@pytest.mark.parametrize("who", ALLOWED)
async def test_editing_someone_elses_entry_works_for_an_agent_of_a_manager_an_administrator_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await _changed_then_deleted(client, db_session, w, who, await new_entry(db_session, w, "leo"))


async def test_an_entry_of_another_agent_of_the_same_person_counts_as_someone_elses(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Leo may not edit the entries of other accounts, so his second agent may not edit his first one's."""
    w = world
    entry_id = await new_entry(db_session, w, "for_leo")
    _refused(await _patch(client, w, "for_leo2", entry_id))
    await _unchanged(db_session, entry_id)
    await _audited(db_session, w, "for_leo2", permission=MANAGE)


async def test_an_agent_moved_to_another_person_may_not_change_time_it_logged_for_the_first(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Mia's agent moves to Leo (log time, reads every entry): what it logged for Mia is somebody else's now."""
    w = world
    entry_id = await new_entry(db_session, w, "for_mia")
    w.user("for_mia").works_for_id = w.user("leo").id
    await db_session.commit()
    clear_role_cache(db_session)

    _refused(await _patch(client, w, "for_mia", entry_id))
    await _unchanged(db_session, entry_id)
    _refused(await _delete(client, w, "for_mia", entry_id))
    await _unchanged(db_session, entry_id)
    await _audited(db_session, w, "for_mia", permission=MANAGE)


async def test_an_entry_without_an_issue_needs_only_the_permission(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Oli cannot see ``seed`` but may change a project-level entry; Leo still may not change Mia's."""
    w = world
    entry_id = await new_entry(db_session, w, "mia", on_issue=False)
    _refused(await _patch(client, w, "for_leo", entry_id))
    await _unchanged(db_session, entry_id)
    await _changed_then_deleted(client, db_session, w, "for_oli", entry_id)


# ---------------------------------------------------------------------------
# The agent's own entry and the person's own entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED_FOR_OWN)
async def test_editing_the_agents_own_entry_is_refused_when_the_person_may_not_log_or_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, who)
    if who == "for_pat":  # Pat reads no time in the project: the entry is hidden from her agent
        _hidden(await _patch(client, w, who, entry_id))
        _hidden(await _delete(client, w, who, entry_id))
        await _unchanged(db_session, entry_id)
        return
    _refused(await _patch(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    _refused(await _delete(client, w, who, entry_id))
    await _unchanged(db_session, entry_id)
    await _audited(db_session, w, who, permission=MANAGE if who == "for_oli" else LOG)


@pytest.mark.parametrize(
    ("who", "owner"),
    [
        ("for_leo", "for_leo"),  # the agent's own: Leo logs time
        ("for_leo", "leo"),  # the person's own: Leo may edit it himself
        ("for_oli", "oli"),  # the person's own on an issue she cannot see: she still opens it
        ("for_sue", "sue"),  # the person's own, read through "own" time entry visibility
        ("for_sue", "for_sue"),  # the agent's own: Sue sees the issue
    ],
)
async def test_an_agent_may_change_its_own_and_its_persons_entries_when_the_person_may(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, owner: str
) -> None:
    w = world
    await _changed_then_deleted(client, db_session, w, who, await new_entry(db_session, w, owner))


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
