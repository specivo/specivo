"""New AI usage logged over REST and pushed by the reporter ingest, by an agent acting for a person.

World: ``on_behalf_ai_usage_world``, plus ``log_ai_usage_for_others`` in
``home`` for every agent and for Mia, so each refusal below is the person's,
not the agent's. ``AiUsageService.require_can_log`` runs
``ai_usage_write_guard.ai_usage_log``: the person's own usage and the agent's own
need the person's ``log_ai_usage``, anybody else's
``log_ai_usage_for_others``, and the person must see the issue. A refusal is
403 ``on_behalf_of_not_permitted``, audited, with nothing stored; a project the
person cannot reach is hidden from the agent instead (404, audited the same way). The ingest
rejects only the refused record and stores the others of the batch; an
attribution hint it only inferred is dropped without an audit row. Agents
for people who may, autonomous agents and people keep their rules.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.services import acting_principal, ai_usage_write_guard
from specivo.services.auth_service import _make_access_token
from tests.integration.on_behalf_ai_usage_world import REFUSED, World, build_world, grant, new_entry, stored_entry
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

LOG = "log_ai_usage"
FOR_OTHERS = "log_ai_usage_for_others"
DAY = "2026-03-10"
#: The world's agents, each given ``log_ai_usage_for_others`` in ``home``.
AGENTS = (
    "for_mia",
    "for_leo",
    "for_vic",
    "for_oli",
    "for_pat",
    "for_sue",
    "for_ada",
    "for_leo2",
    "root_for_vic",
    "root_for_ada",
    "loner",
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "OBL")
    for who in (*AGENTS, "mia"):
        await grant(db_session, w, who, w.project, [FOR_OTHERS])
    return w


def _headers(w: World, who: str) -> dict[str, str]:
    token = w.keys.get(who) or w.person_keys.get(who) or _make_access_token(w.user(who), get_settings())
    return {"Authorization": f"Bearer {token}"}


def _body(**kw: Any) -> dict[str, Any]:
    return {"tool": "claude-code", "model": "lab-model-1", "usage_date": DAY, "tokens": {"input": 1000}} | kw


async def _log(client: AsyncClient, w: World, who: str, *, mine: bool = False, **kw: Any) -> Response:
    url = "/api/v1/my/ai-usage/" if mine else f"/api/v1/projects/{w.project.key}/ai-usage/"
    return await client.post(url, json=_body(**kw), headers=_headers(w, who))


async def _reported_by(db: AsyncSession, w: World, who: str) -> int:
    stmt = select(func.count()).select_from(AiUsageEntry).where(AiUsageEntry.reporter_user_id == w.user(who).id)
    return int(await db.scalar(stmt) or 0)


#: Agents whose person cannot reach ``home`` (``pat``): the project is hidden from them (404), audited
#: naming no permission. An agent reaches only the projects its person reaches.
OUT_OF_REACH = frozenset({"for_pat"})


async def _refused(db: AsyncSession, w: World, resp: Response, who: str, permission: str | None) -> None:
    if who in OUT_OF_REACH:
        assert resp.status_code == 404, resp.text
        assert resp.json()["errors"][0]["code"] == "not_found", resp.text
        permission = None
    else:
        assert resp.status_code == 403, resp.text
        assert resp.json()["errors"][0]["code"] == REFUSED, resp.text
    assert "Seed" not in resp.text
    assert await _reported_by(db, w, who) == 0
    rows = await refusals(db, w.user(who))
    assert rows, "the refusal was not audited"
    assert {(row.details["reason"], row.permission) for row in rows} == {(REFUSED, permission)}
    assert {row.details["on_behalf_of"] for row in rows} == {w.user(who).works_for_id}


# ---------------------------------------------------------------------------
# REST: the project route and /my/ai-usage/
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["for_vic", "for_pat", "root_for_vic"])
async def test_own_usage_is_refused_when_the_person_may_not_log(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    await _refused(db_session, world, await _log(client, world, who), who, LOG)


async def test_own_usage_on_an_issue_the_person_cannot_see_is_hidden(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The issue is hidden from the agent as from its person: 404 like a missing one, nothing stored."""
    w = world
    resp = await _log(client, w, "for_oli", issue_id=w.seed_id)
    assert resp.status_code == 404 and resp.json()["errors"][0]["code"] == "not_found", resp.text
    assert "Seed" not in resp.text
    assert await _reported_by(db_session, w, "for_oli") == 0
    # Without the issue Oli may log in the project.
    assert (await _log(client, w, "for_oli")).status_code == 201


@pytest.mark.parametrize("who", ["for_mia", "for_leo", "for_ada", "root_for_ada", "loner"])
async def test_own_usage_works_for_a_person_who_may_and_for_an_autonomous_agent(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _log(client, w, who, issue_id=w.seed_id)
    assert resp.status_code == 201, resp.text
    assert resp.json()["issue_key"] == w.seed_key
    assert await refusals(db_session, w.user(who)) == []


@pytest.mark.parametrize(("who", "target"), [("for_vic", "leo"), ("for_leo", "mia"), ("for_sue", "leo")])
async def test_usage_for_somebody_else_needs_the_persons_right_to_log_for_others(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, target: str
) -> None:
    w = world
    resp = await _log(client, w, who, on_behalf_of=w.user(target).login)
    await _refused(db_session, w, resp, who, FOR_OTHERS)


async def test_an_agent_cannot_tell_logins_apart_where_its_person_may_not_log_for_others(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Vic's agent may log for others itself; Vic may not: every login gets the same refusal."""
    w = world
    answers = set()
    for login in ("obl_nobody", w.user("pat").login, w.user("ada").login, w.user("leo").login):
        resp = await _log(client, w, "for_vic", on_behalf_of=login)
        assert resp.status_code == 403, resp.text
        answers.add(resp.text)
    assert len(answers) == 1, answers
    assert REFUSED in answers.pop()
    assert await _reported_by(db_session, w, "for_vic") == 0
    assert await refusals(db_session, w.user("for_vic"))


async def test_an_agent_cannot_tell_logins_apart_in_the_ingest_either(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    logins = ("obl_nobody", w.user("pat").login, w.user("leo").login)
    records = [
        _record(f"obl-enum-{i}", project_key=w.project.key) | {"on_behalf_of": login} for i, login in enumerate(logins)
    ]
    results = await _ingest(client, w, "for_vic", *records)
    assert {(r["status"], r["error"]["code"], r["error"]["message"]) for r in results} == {
        ("rejected", "forbidden", results[0]["error"]["message"])
    }, results
    assert await _reported_by(db_session, w, "for_vic") == 0


@pytest.mark.parametrize(("who", "target"), [("for_mia", "leo"), ("loner", "leo"), ("for_leo", "leo")])
async def test_usage_for_somebody_else_works_when_allowed_and_for_the_agents_own_person(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, target: str
) -> None:
    w = world
    resp = await _log(client, w, who, on_behalf_of=w.user(target).login, issue_id=w.seed_id)
    assert resp.status_code == 201, resp.text
    assert resp.json()["user"]["id"] == w.user(target).id
    assert await refusals(db_session, w.user(who)) == []


async def test_an_idempotent_log_is_refused_like_a_plain_one(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _log(client, w, "for_vic", idempotency_key="obl-retry-1")
    await _refused(db_session, w, resp, "for_vic", LOG)


async def test_unassigned_usage_of_the_agent_needs_nothing_and_somebody_elses_needs_an_admin_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    assert (await _log(client, w, "for_vic", mine=True)).status_code == 201
    resp = await _log(client, w, "root_for_ada", mine=True, on_behalf_of=w.user("leo").login)
    assert resp.status_code == 201, resp.text
    # An administrator account working for a person who is not one acts without admin rights.
    resp = await _log(client, w, "root_for_vic", mine=True, on_behalf_of=w.user("leo").login)
    assert resp.status_code == 403, resp.text
    assert await _reported_by(db_session, w, "root_for_vic") == 0


async def test_the_guard_refuses_unassigned_usage_of_others_for_a_person_who_is_not_an_admin(
    db_session: AsyncSession, world: World
) -> None:
    """The administrator rule of the guard itself (the actor's check refuses such an agent first).

    Unaudited here (``audit=False``): outside a request the audit row would go
    through a session of its own; the REST tests cover the audit.
    """
    w = world
    guard = ai_usage_write_guard.ai_usage_log
    with acting_principal.as_account(w.user("root_for_vic")):
        with pytest.raises(acting_principal.OnBehalfOfError) as exc:
            await guard(db_session, w.user("root_for_vic"), w.user("leo"), None, None, audit=False)
        assert exc.value.code == REFUSED
        # The agent's own and its person's unassigned usage need nothing.
        for target in ("root_for_vic", "vic"):
            await guard(db_session, w.user("root_for_vic"), w.user(target), None, None, audit=False)
    with acting_principal.as_account(w.user("root_for_ada")):
        await guard(db_session, w.user("root_for_ada"), w.user("leo"), None, None, audit=False)


async def test_people_keep_their_rules(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    for who in ("mia", "leo"):
        assert (await _log(client, w, who, issue_id=w.seed_id)).status_code == 201
    resp = await _log(client, w, "vic")
    assert resp.status_code == 403
    assert resp.json()["errors"][0]["code"] != REFUSED
    assert await refusals(db_session, w.user("vic")) == []


# ---------------------------------------------------------------------------
# Reporter ingest
# ---------------------------------------------------------------------------


def _record(key: str, **attribution: str) -> dict[str, Any]:
    return {
        "idempotency_key": key,
        "tool": "claude-code",
        "provider": "testlab",
        "model": "lab-model-1",
        "usage_date": DAY,
        "tokens": {"input": 1000, "output": 100},
        "attribution": attribution,
    }


async def _ingest(client: AsyncClient, w: World, who: str, *records: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.post(
        "/api/v1/ai-usage/ingest/",
        json={"schema": "specivo.ai-usage.v1", "client": {"name": "obl-tests"}, "records": list(records)},
        headers=_headers(w, who),
    )
    assert resp.status_code == 200, resp.text
    results: list[dict[str, Any]] = resp.json()["results"]
    return results


async def _entry(db: AsyncSession, w: World, who: str, key: str) -> AiUsageEntry | None:
    stmt = select(AiUsageEntry).where(AiUsageEntry.user_id == w.user(who).id, AiUsageEntry.idempotency_key == key)
    return await db.scalar(stmt.execution_options(populate_existing=True))


async def test_ingest_skips_the_refused_bucket_and_stores_the_others(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    results = await _ingest(
        client,
        w,
        "for_oli",
        _record("obl-hidden", issue_ref=w.seed_key),
        _record("obl-project", project_key=w.project.key),
        _record("obl-none"),
    )
    assert [r["status"] for r in results] == ["rejected", "created", "created"], results
    assert results[0]["error"]["code"] == "not_found"
    assert "Seed" not in str(results[0])
    assert await _entry(db_session, w, "for_oli", "obl-hidden") is None
    project_entry = await _entry(db_session, w, "for_oli", "obl-project")
    assert project_entry is not None and project_entry.project_id == w.project.id
    assert project_entry.issue_id is None
    unassigned = await _entry(db_session, w, "for_oli", "obl-none")
    assert unassigned is not None and unassigned.project_id is None
    # Hidden like a missing issue: nothing to audit.
    assert await refusals(db_session, w.user("for_oli")) == []


async def test_ingest_refuses_a_project_the_person_may_not_log_in(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    results = await _ingest(
        client, w, "for_vic", _record("obl-vic-project", project_key=w.project.key), _record("obl-vic-none")
    )
    assert [r["status"] for r in results] == ["rejected", "created"], results
    assert await _entry(db_session, w, "for_vic", "obl-vic-project") is None
    assert await refusals(db_session, w.user("for_vic"))


async def test_ingest_drops_an_inferred_issue_the_person_cannot_see_without_an_audit_row(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    results = await _ingest(client, w, "for_oli", _record("obl-branch", git_branch=f"feat/{w.seed_key}-login"))
    assert results[0]["status"] == "created", results
    assert [p["code"] for p in results[0]["warnings"]] == ["attribution_dropped"]
    entry = await _entry(db_session, w, "for_oli", "obl-branch")
    assert entry is not None and entry.issue_id is None
    assert await refusals(db_session, w.user("for_oli")) == []


async def test_ingest_drops_an_agent_log_issue_the_person_cannot_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The issue is hidden from the agent as from its person: dropped as a missing issue would be."""
    w = world
    results = await _ingest(
        client, w, "for_oli", _record("obl-agent-log", issue_ref=w.seed_key, issue_ref_source="agent_log")
    )
    assert results[0]["status"] == "created", results
    assert [p["code"] for p in results[0]["warnings"]] == ["attribution_dropped"]
    entry = await _entry(db_session, w, "for_oli", "obl-agent-log")
    assert entry is not None and entry.issue_id is None


async def test_ingest_refuses_to_reattribute_a_bucket_to_an_issue_the_person_cannot_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    first = await _ingest(client, w, "for_oli", _record("obl-refine", project_key=w.project.key))
    assert first[0]["status"] == "created", first
    again = await _ingest(client, w, "for_oli", _record("obl-refine", issue_ref=w.seed_key))
    assert again[0]["status"] == "rejected" and again[0]["error"]["code"] == "not_found", again
    entry = await _entry(db_session, w, "for_oli", "obl-refine")
    assert entry is not None and entry.issue_id is None and entry.revision == 1


async def test_ingest_refuses_a_replay_where_the_person_may_not_log(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A bucket stored before (say, while Vic could still log) is not rewritten for an agent of Vic's."""
    w = world
    agent = w.user("for_vic")
    db_session.add(
        AiUsageEntry(
            project_id=w.project.id,
            user_id=agent.id,
            reporter_user_id=agent.id,
            source="reporter",
            idempotency_key="obl-replay",
            attribution_method="explicit",
            tool_slug="claude-code",
            model="lab-model-1",
            usage_date=date(2026, 3, 10),
            priced_at=datetime(2026, 3, 10, tzinfo=UTC),
            input=10,
            revision=1,
        )
    )
    await db_session.commit()
    results = await _ingest(client, w, "for_vic", _record("obl-replay"))
    assert results[0]["status"] == "rejected" and results[0]["error"]["code"] == "forbidden", results
    entry = await _entry(db_session, w, "for_vic", "obl-replay")
    assert entry is not None and entry.input == 10 and entry.revision == 1
    assert await refusals(db_session, agent)


def _reported_entry(w: World, who: str, key: str, *, issue: bool) -> AiUsageEntry:
    agent = w.user(who)
    return AiUsageEntry(
        project_id=w.project.id,
        issue_id=w.seed_id if issue else None,
        user_id=agent.id,
        reporter_user_id=agent.id,
        source="reporter",
        idempotency_key=key,
        external_session_id="obl-session",
        attribution_method="explicit",
        tool_slug="claude-code",
        model="lab-model-1",
        usage_date=date(2026, 3, 10),
        priced_at=datetime(2026, 3, 10, tzinfo=UTC),
        input=10,
        revision=1,
    )


async def test_ingest_refuses_a_replay_on_an_issue_the_person_no_longer_sees(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Oli may log in the project but cannot see ``seed``: a resend of a bucket on it is refused."""
    w = world
    db_session.add(_reported_entry(w, "for_oli", "obl-on-seed", issue=True))
    await db_session.commit()
    results = await _ingest(client, w, "for_oli", _record("obl-on-seed"))
    assert results[0]["status"] == "rejected" and results[0]["error"]["code"] == "forbidden", results
    entry = await _entry(db_session, w, "for_oli", "obl-on-seed")
    assert entry is not None and entry.input == 10 and entry.revision == 1
    assert await refusals(db_session, w.user("for_oli"))


def _activity(usage_key: str) -> dict[str, Any]:
    return {
        "idempotency_key": f"act-{usage_key}",
        "usage_key": usage_key,
        "tool": "claude-code",
        "session_id": "obl-session",
        "usage_date": DAY,
        "level": "counts",
        "activity_version": 1,
        "categories": {"edit": {"count": 5, "seconds": 30}},
    }


@pytest.mark.parametrize(("who", "status"), [("for_oli", "rejected"), ("for_vic", "rejected"), ("loner", "created")])
async def test_activity_ingest_holds_an_agent_to_its_persons_rights(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, status: str
) -> None:
    w = world
    db_session.add(_reported_entry(w, who, f"obl-act-{who}", issue=True))
    await db_session.commit()
    resp = await client.post(
        "/api/v1/agent-activity/ingest",
        json={
            "schema": "specivo.agent-activity.v1",
            "client": {"name": "obl-tests", "version": "0.1.0"},
            "records": [_activity(f"obl-act-{who}")],
        },
        headers=_headers(w, who),
    )
    assert resp.status_code == 200, resp.text
    [result] = resp.json()["results"]
    assert result["status"] == status, result
    if status == "rejected":
        assert result["error"]["code"] == "forbidden", result
        assert await refusals(db_session, w.user(who))
    else:
        assert await refusals(db_session, w.user(who)) == []


async def test_moving_somebody_elses_entry_to_another_project_needs_the_persons_right(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Mia may edit Leo's entry in ``home`` but cannot log for others in ``away``; an autonomous agent may."""
    w = world
    for who in ("for_mia", "loner"):
        await grant(db_session, w, who, w.away, [FOR_OTHERS])
    entry_id = await new_entry(db_session, w, "leo")
    resp = await client.patch(
        f"/api/v1/ai-usage/{entry_id}/", json={"project_key": w.away.key}, headers=_headers(w, "for_mia")
    )
    # Mia cannot reach ``away`` at all, so neither does her agent: the project is hidden (404), audited.
    assert resp.status_code == 404 and resp.json()["errors"][0]["code"] == "not_found", resp.text
    entry = await stored_entry(db_session, entry_id)
    assert entry is not None and entry.project_id == w.project.id
    rows = await refusals(db_session, w.user("for_mia"))
    assert {(row.project_id, row.permission, row.details["reason"]) for row in rows} == {(w.away.id, None, REFUSED)}
    resp = await client.patch(
        f"/api/v1/ai-usage/{entry_id}/", json={"project_key": w.away.key}, headers=_headers(w, "loner")
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("who", ["loner", "for_mia", "mia"])
async def test_ingest_keeps_working_for_autonomous_agents_agents_of_people_who_may_and_people(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    results = await _ingest(client, w, who, _record(f"obl-ok-{who}", issue_ref=w.seed_key))
    assert results[0]["status"] == "created", results
    entry = await stored_entry(db_session, results[0]["entry_id"])
    assert entry is not None and entry.issue_id == w.seed_id
    assert await refusals(db_session, w.user(who)) == []
