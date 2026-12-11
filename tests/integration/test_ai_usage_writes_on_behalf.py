"""AI usage entry edits, exclusions, inclusions and deletions over REST by an agent acting for a person.

World: ``on_behalf_ai_usage_world``. An agent never exceeds the person it
acts for: ``AiUsageService.update``, ``set_excluded`` and ``delete`` refuse a
service account whose person could not make the change themselves
(``ai_usage_write_guard.ai_usage_edit``), with 403 ``on_behalf_of_not_permitted``,
an audit row, and the entry unchanged. Every agent of the world holds
``manage_ai_usage`` itself (two are administrators), so each refusal is the
person's. The person's own entries and the agent's own need ``log_ai_usage``;
anybody else's need ``manage_ai_usage``. The person must see the entry's
issue and, except for the agent's own entries, read the entry. An agent for
a person who may works, an autonomous agent keeps its own rights, and people
signed in are not affected.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.services.auth_service import _make_access_token
from tests.integration.on_behalf_ai_usage_world import (
    COMMENT,
    INACTIVE,
    REFUSED,
    World,
    build_world,
    new_entry,
    stored_entry,
)
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MANAGE = "manage_ai_usage"
LOG = "log_ai_usage"
#: Agents whose person may not change somebody else's entry: no ``manage_ai_usage``,
#: no ``log_ai_usage``, cannot see ``seed``, outside the project, reads only her own
#: entries; and an administrator account whose person may not.
BARRED_FOR_OTHERS = ("for_leo", "for_vic", "for_oli", "for_pat", "for_sue", "root_for_vic")
#: Agents whose person may not change even the agent's own entry, and the permission audited.
BARRED_FOR_OWN = {"for_vic": LOG, "for_oli": MANAGE, "for_pat": LOG, "root_for_vic": LOG}
#: Agents that keep working on anybody's entry: for a manager, for an administrator, for nobody.
ALLOWED = ("for_mia", "for_ada", "root_for_ada", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBU")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    headers = {"Authorization": f"Bearer {token}"}
    return await client.request(method, f"/api/v1/ai-usage/{url}", json=body, headers=headers)


async def _patch(client: AsyncClient, w: World, who: str, entry_id: int) -> Response:
    return await _send(client, w, who, "PATCH", f"{entry_id}/", {"comments": "Changed"})


#: Agents whose person cannot read Mia's entry on ``seed`` (cannot see the issue, outside the project,
#: reads only their own usage): it is hidden from them like a missing entry (404), as reads bind an
#: agent to its person.
HIDDEN_FROM = frozenset({"for_oli", "for_pat", "for_leo", "for_sue"})


def _refused(resp: Response, code: str = REFUSED) -> None:
    if code == "not_found":
        assert resp.status_code == 404 and resp.json()["errors"][0]["code"] == code, resp.text
        assert "Seed" not in resp.text
        return
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == code, resp.text
    assert "Seed" not in resp.text


async def _set_excluded(db: AsyncSession, entry_id: int, excluded: bool) -> None:
    entry = await stored_entry(db, entry_id)
    assert entry is not None
    entry.excluded_at = utcnow() if excluded else None
    await db.commit()


async def _unchanged(db: AsyncSession, entry_id: int, *, excluded: bool = False) -> None:
    entry = await stored_entry(db, entry_id)
    assert entry is not None
    assert entry.comments == COMMENT and entry.revision == 1
    assert entry.is_excluded is excluded


async def _every_write_refused(
    client: AsyncClient, db: AsyncSession, w: World, who: str, entry_id: int, code: str = REFUSED
) -> None:
    """Edit, exclude, include (of an excluded entry) and delete are all refused; the entry stays as it was."""
    _refused(await _patch(client, w, who, entry_id), code)
    _refused(await _send(client, w, who, "POST", f"{entry_id}/exclude/"), code)
    await _unchanged(db, entry_id)
    await _set_excluded(db, entry_id, True)
    _refused(await _send(client, w, who, "POST", f"{entry_id}/include/"), code)
    _refused(await _send(client, w, who, "DELETE", f"{entry_id}/"), code)
    await _unchanged(db, entry_id, excluded=True)


async def _every_write_works(client: AsyncClient, db: AsyncSession, w: World, who: str, entry_id: int) -> None:
    resp = await _patch(client, w, who, entry_id)
    assert resp.status_code == 200, resp.text
    entry = await stored_entry(db, entry_id)
    assert entry is not None and entry.comments == "Changed"
    resp = await _send(client, w, who, "POST", f"{entry_id}/exclude/")
    assert resp.status_code == 200 and resp.json()["excluded"] is True, resp.text
    resp = await _send(client, w, who, "POST", f"{entry_id}/include/")
    assert resp.status_code == 200 and resp.json()["excluded"] is False, resp.text
    assert (await _send(client, w, who, "DELETE", f"{entry_id}/")).status_code == 204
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
async def test_changing_someone_elses_entry_is_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, "mia")
    if who in HIDDEN_FROM:
        await _every_write_refused(client, db_session, w, who, entry_id, code="not_found")
        return
    await _every_write_refused(client, db_session, w, who, entry_id)
    await _audited(db_session, w, who, permission=MANAGE)


@pytest.mark.parametrize("who", ALLOWED)
async def test_changing_someone_elses_entry_works_for_an_agent_of_a_manager_an_administrator_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await _every_write_works(client, db_session, w, who, await new_entry(db_session, w, "leo"))


async def test_an_entry_of_another_agent_of_the_same_person_counts_as_someone_elses(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Leo reads only his own usage: his second agent does not find his first one's entry."""
    w = world
    entry_id = await new_entry(db_session, w, "for_leo")
    _refused(await _patch(client, w, "for_leo2", entry_id), "not_found")
    await _unchanged(db_session, entry_id)


async def test_an_entry_without_an_issue_needs_only_the_permission(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Oli cannot see ``seed`` but may change a project-level entry; Leo reads only his own: no Mia entry."""
    w = world
    entry_id = await new_entry(db_session, w, "mia", on_issue=False)
    _refused(await _patch(client, w, "for_leo", entry_id), "not_found")
    await _unchanged(db_session, entry_id)
    await _every_write_works(client, db_session, w, "for_oli", entry_id)


# ---------------------------------------------------------------------------
# The agent's own entry and the person's own entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", sorted(BARRED_FOR_OWN))
async def test_changing_the_agents_own_entry_is_refused_when_the_person_may_not_log_or_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, who)
    await _every_write_refused(client, db_session, w, who, entry_id)
    await _audited(db_session, w, who, permission=BARRED_FOR_OWN[who])


async def test_the_persons_own_entry_on_an_issue_the_person_cannot_see_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Oli logged usage on ``seed`` before losing sight of it: her agent may not touch it."""
    w = world
    entry_id = await new_entry(db_session, w, "oli")
    _refused(await _patch(client, w, "for_oli", entry_id))
    await _unchanged(db_session, entry_id)
    await _audited(db_session, w, "for_oli", permission=MANAGE)


@pytest.mark.parametrize(
    ("who", "owner"),
    [
        ("for_leo", "for_leo"),  # the agent's own: Leo logs usage
        ("for_leo", "leo"),  # the person's own: Leo may change it himself
        ("for_sue", "sue"),  # the person's own, read through "own" AI usage visibility
        ("for_sue", "for_sue"),  # the agent's own: Sue sees the issue, not the entry
    ],
)
async def test_an_agent_may_change_its_own_and_its_persons_entries_when_the_person_may(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, owner: str
) -> None:
    w = world
    await _every_write_works(client, db_session, w, who, await new_entry(db_session, w, owner))


# ---------------------------------------------------------------------------
# Unassigned entries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["for_pat", "for_vic"])
async def test_the_agents_own_unassigned_entry_needs_no_permission_of_the_person(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    """Anybody may log unassigned usage for themselves, so Pat (no membership) and Vic (no ``log_ai_usage``) may."""
    w = world
    await _every_write_works(client, db_session, w, who, await new_entry(db_session, w, who, assigned=False))


async def test_someone_elses_unassigned_entry_works_for_an_administrator_agent_of_an_administrator(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, "mia", assigned=False)
    await _every_write_works(client, db_session, w, "root_for_ada", entry_id)


async def test_the_persons_own_unassigned_entry_works_for_an_administrator_agent_of_an_administrator(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Only an administrator agent opens somebody else's unassigned entry; Ada reads her own."""
    w = world
    await _every_write_works(
        client, db_session, w, "root_for_ada", await new_entry(db_session, w, "ada", assigned=False)
    )


async def test_someone_elses_unassigned_entry_stays_closed_to_an_administrator_agent_of_a_non_administrator(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent holds no admin rights for Vic, so it cannot even open Mia's unassigned entry.

    The actor's own rules refuse it before the guard (no refusal is audited): the guard's
    branch for somebody else's unassigned entry is defence in depth.
    """
    w = world
    entry_id = await new_entry(db_session, w, "mia", assigned=False)
    resp = await _patch(client, w, "root_for_vic", entry_id)
    assert resp.status_code in (403, 404), resp.text
    await _unchanged(db_session, entry_id)
    assert await refusals(db_session, w.user("root_for_vic")) == []


# ---------------------------------------------------------------------------
# Moving an entry
# ---------------------------------------------------------------------------


async def test_moving_the_agents_own_entry_to_a_project_the_person_cannot_log_in_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent may log in ``away``; Mia is not a member there, so ``away`` is hidden from her agent (404)."""
    w = world
    entry_id = await new_entry(db_session, w, "for_mia")
    resp = await _send(client, w, "for_mia", "PATCH", f"{entry_id}/", {"project_key": w.away.key})
    assert resp.status_code == 404 and resp.json()["errors"][0]["code"] == "not_found", resp.text
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None and (entry.project_id, entry.issue_id) == (w.project.id, w.seed_id)
    await _audited(db_session, w, "for_mia")
    rows = await refusals(db_session, w.user("for_mia"))
    assert {(row.project_id, row.permission) for row in rows} == {(w.away.id, None)}


async def test_moving_the_agents_own_entry_works_where_the_person_logs_usage(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, "for_leo")
    resp = await _send(client, w, "for_leo", "PATCH", f"{entry_id}/", {"project_key": w.away.key})
    assert resp.status_code == 200, resp.text
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None and (entry.project_id, entry.issue_id) == (w.away.id, None)
    assert await refusals(db_session, w.user("for_leo")) == []


async def test_moving_an_entry_onto_an_issue_the_person_cannot_see_is_hidden(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Oli may change Mia's project-level entry, but ``seed``, which she cannot see, is missing for her agent."""
    w = world
    entry_id = await new_entry(db_session, w, "mia", on_issue=False)
    _refused(await _send(client, w, "for_oli", "PATCH", f"{entry_id}/", {"issue_id": w.seed_id}), "not_found")
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None and entry.issue_id is None
    resp = await _send(client, w, "for_mia", "PATCH", f"{entry_id}/", {"issue_id": w.seed_id})
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# An inactive person, people
# ---------------------------------------------------------------------------


async def test_an_agent_whose_person_is_inactive_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """End to end: the key's activation already refuses every call of the agent, before the guard."""
    w = world
    own_id = await new_entry(db_session, w, "for_ina")
    others_id = await new_entry(db_session, w, "mia")
    w.user("ina").status = "deactivated"
    await db_session.commit()
    for entry_id in (own_id, others_id):
        await _every_write_refused(client, db_session, w, "for_ina", entry_id, INACTIVE)
    await _audited(db_session, w, "for_ina", INACTIVE)


async def test_people_signed_in_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Leo changes his own entry only; Mia changes anybody's; neither gets the agents' refusal."""
    w = world
    mias = await new_entry(db_session, w, "mia")
    leos = await new_entry(db_session, w, "leo")
    resp = await _patch(client, w, "leo", mias)
    assert resp.status_code in (403, 404) and resp.json()["errors"][0]["code"] != REFUSED, resp.text
    await _unchanged(db_session, mias)
    assert (await _patch(client, w, "leo", leos)).status_code == 200
    assert (await _send(client, w, "mia", "POST", f"{leos}/exclude/")).status_code == 200
    assert (await _send(client, w, "mia", "POST", f"{leos}/include/")).status_code == 200
    assert (await _send(client, w, "mia", "DELETE", f"{leos}/")).status_code == 204
    assert await stored_entry(db_session, leos) is None
    assert await refusals(db_session, w.user("leo")) == []
    assert await refusals(db_session, w.user("mia")) == []


# ---------------------------------------------------------------------------
# Billing override: the account is checked with the person's view
# ---------------------------------------------------------------------------


async def test_a_billing_override_uses_the_view_of_the_person_the_agent_works_for(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Leo's agent may set Leo's personal account on Leo's entry; Mia's agent, like Mia, may not see it."""
    from specivo.services.ai_billing_account_service import AiBillingAccountService, BillingAccountInput

    w = world
    account = await AiBillingAccountService().create(
        db_session,
        BillingAccountInput(slug="obu-leo-key", name="Leo key", kind="api_key", payer="employee"),
        owner=w.user("leo"),
        actor=w.user("ada"),
    )
    await db_session.commit()
    entry_id = await new_entry(db_session, w, "leo")
    body = {"billing_account_id": account.id}

    hidden = await _send(client, w, "for_mia", "PATCH", f"{entry_id}/", body)
    assert hidden.status_code == 422, hidden.text
    assert hidden.json()["errors"][0]["code"] == "ai_usage_billing_account_unknown"

    resp = await _send(client, w, "for_leo", "PATCH", f"{entry_id}/", body)
    assert resp.status_code == 200, resp.text
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None
    assert (entry.billing_method, entry.billing_account_id) == ("manual", account.id)

    # Leo's account is Leo's alone: not on the agent's own entry.
    agents_own = await new_entry(db_session, w, "for_leo")
    foreign = await _send(client, w, "for_leo", "PATCH", f"{agents_own}/", body)
    assert foreign.status_code == 422, foreign.text
    assert foreign.json()["errors"][0]["code"] == "ai_usage_billing_account_unknown"
