"""The on-behalf-of sweep: every write of the meetings area, as a service account bound by its person.

Two service accounts of the canary world, both participants of the restricted meeting:

- ``agent_S`` works for ``member``, who is not a participant: for every write on the meeting the meeting does not
  exist (404, as for a missing one), nothing is written and nothing of the meeting is in the answer. The creates
  that would leave its person outside the meeting are refused with 403 ``on_behalf_of_not_permitted``. The
  refusal writes one throttled ``on_behalf_of_refused`` audit row (never the meeting).
- ``manager``, ``member`` and ``group_member``, persons who are no participants, write with their own keys: every
  write on the meeting is refused as for a missing one, and nothing is written;
- every refusal is compared with the answer for a missing meeting (the same case sent to one);
- ``agent_T`` works for ``deleter``, who is one: the write succeeds, changes what the table says it changes, and
  the record names both the account and the person.

Both are non-admin. The cases are data in ``leak_writes.WRITES``; the registry test fails when a write route of
the area has no case.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.leak_world import (
    REDACTED,
    CanaryWorld,
)
from tests.integration.leak_writes import WRITES, MissingTwin, WriteCase, fingerprint
from tests.integration.meeting_world import forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

HIDDEN_AGENT, ALLOWED_AGENT = "agent", "agent_for_deleter"


def _leaks(cw: CanaryWorld, text: str) -> list[str]:
    return [s for s in (*cw.forbidden, REDACTED) if s in text]


async def _refusal_problems(
    client: AsyncClient, db: AsyncSession, cw: CanaryWorld, who: str, case: WriteCase
) -> tuple[list[str], Response]:
    """*case* as *who*: its answer carries nothing of the meeting, and a refusal writes nothing and equals the
    answer for a missing meeting (the same case sent to one, :class:`MissingTwin`)."""
    before = await fingerprint(db, cw)
    resp = await case.request(client, cw, who)
    after = await fingerprint(db, cw)
    where = f"[{case.id}] {who}: {case.method} {case.route}"
    problems = [f"{where}: the answer holds {leaked}"] if (leaked := _leaks(cw, resp.text)) else []
    if resp.status_code >= 400:
        if before != after:
            problems.append(f"{where}: refused ({resp.status_code}) but the tables changed")
        if case.twin:
            twin = MissingTwin(client, cw, who)
            gone = await case.request(twin, cw, who)  # type: ignore[arg-type]
            if twin.normalise(resp) != twin.normalise(gone):
                problems.append(
                    f"{where}: the refusal differs from a missing meeting's: {resp.status_code} {resp.text[:160]!r}"
                    f" vs {gone.status_code} {gone.text[:160]!r}"
                )
    return problems, resp


async def test_a_write_by_an_agent_whose_person_may_not_open_the_meeting_is_refused_and_leaves_nothing(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    problems: list[str] = []
    refusals = 0
    for case in WRITES:
        found, resp = await _refusal_problems(client, db_session, canary, HIDDEN_AGENT, case)
        problems += found
        where = f"[{case.id}] {case.method} {case.route}"
        if resp.status_code not in case.hidden:
            problems.append(f"{where}: status {resp.status_code}, expected {case.hidden}: {resp.text[:200]}")
        if resp.status_code >= 400:
            refusals += 1
            if resp.status_code == 403 and case.id.startswith("meeting.create"):
                code = resp.json()["errors"][0]["code"]
                if code != "on_behalf_of_not_permitted":
                    problems.append(f"{where}: 403 code {code!r}, expected on_behalf_of_not_permitted")
    assert refusals >= 25, f"only {refusals} refusals: the sweep is not exercising the writes"
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("who", ["manager", "member", "group_member"])
async def test_a_non_participant_writing_with_their_own_key_gets_the_answer_of_a_missing_meeting(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld, who: str
) -> None:
    """A person who is no participant (the manager and the group member hold manage_meetings) writes on the
    meeting with their own key: every write is refused as for a missing meeting and leaves the tables alone."""
    problems: list[str] = []
    refusals = 0
    for case in WRITES:
        if not case.twin:
            continue
        found, resp = await _refusal_problems(client, db_session, canary, who, case)
        problems += found
        if resp.status_code < 400 and not case.visible:
            problems.append(f"[{case.id}] {who}: written ({resp.status_code}): {resp.text[:200]}")
        refusals += resp.status_code >= 400
    assert refusals >= 25, f"only {refusals} refusals: the sweep is not exercising the writes"
    assert not problems, "\n".join(problems)


async def test_a_refused_write_leaves_an_audit_row_without_the_meeting(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    await forget_audit_throttle()
    case = next(c for c in WRITES if c.id == "meeting.update")
    resp = await case.request(client, canary, HIDDEN_AGENT)
    assert resp.status_code == 404
    actor = canary.world.user(HIDDEN_AGENT)
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == actor.id, SecurityAuditLog.event_type == "on_behalf_of_refused"
    )
    rows = list((await db_session.execute(only_own_audit_rows(stmt))).scalars())
    assert rows, "the refusal writes one on_behalf_of_refused row"
    for row in rows:
        assert not _leaks(canary, str(row.details)), row.details
        assert (row.details or {}).get("reason") == "on_behalf_of_not_permitted", row.details


async def test_the_agent_working_for_a_participant_writes_and_the_record_names_both(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    problems: list[str] = []
    account = canary.world.user(ALLOWED_AGENT).login
    person = canary.world.user("deleter").login
    named = 0
    for case in WRITES:
        before = await fingerprint(db_session, canary)
        resp = await case.request(client, canary, ALLOWED_AGENT)
        after = await fingerprint(db_session, canary)
        where = f"[{case.id}] {case.method} {case.route}"
        if resp.status_code not in case.ok:
            problems.append(f"{where}: status {resp.status_code}, expected {case.ok}: {resp.text[:200]}")
            continue
        if resp.status_code < 300 and case.writes and before == after:
            problems.append(f"{where}: succeeded ({resp.status_code}) but the tables did not change")
        if resp.status_code >= 400 and before != after:
            problems.append(f"{where}: refused ({resp.status_code}) but the tables changed")
        if resp.status_code < 300 and person in resp.text:
            named += 1
            if account not in resp.text:
                problems.append(f"{where}: the record names the person {person} but not the account {account}")
    assert named >= 3, f"only {named} answers named account and person"
    assert not problems, "\n".join(problems)


async def test_no_audit_row_of_any_write_carries_meeting_content(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    """Every write, refused or allowed, leaves security-audit rows with ids and reasons only, no canary text."""
    await forget_audit_throttle()
    for who in (HIDDEN_AGENT, ALLOWED_AGENT):
        for case in WRITES:
            await case.request(client, canary, who)
    rows = list((await db_session.execute(only_own_audit_rows(select(SecurityAuditLog)))).scalars())
    assert rows
    leaking = [f"{row.event_type}: {row.details}" for row in rows if _leaks(canary, str(row.details))]
    assert not leaking, leaking
