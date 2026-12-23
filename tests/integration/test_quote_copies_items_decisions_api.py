"""Quote copies of the other paths: issues made from action items, and decisions whose source is an excerpt.

Readers of ``meeting_world`` (prefix ``QCI``): ``manager`` makes action items,
their issues and decisions (here and, once it joins, in project ``QCIB``);
``author`` redacts in a browser session and reads the decisions of ``QCI``
only. Each path is recorded ``unknown`` and listed on a later redaction of
the meeting, whatever passage it hides.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.decision import Decision
from specivo.models.passage_quote_copy import PassageQuoteCopy
from specivo.models.role import Role
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.meeting_world import World, build_world, call, create_meeting, join
from tests.integration.passage_link_helpers import import_transcript, session_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "The vendor code for the staging vault is Saffron Hall."),
    ("Alex Kim", "Write it down and we rotate it on Monday."),
    ("Nok Sriwan", "Agreed."),
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "QCI")


async def _meeting(client: AsyncClient, w: World, *, transcript: bool = True) -> int:
    number = int((await create_meeting(client, w))["number"])
    if transcript:
        resp = await import_transcript(client, w, number, *CUES)
        assert resp.status_code == 201, resp.text
    return number


def _decisions(w: World) -> str:
    return f"/api/v1/projects/{w.project.key}/decisions/"


async def _redact(client: AsyncClient, w: World, number: int, passage: int) -> dict:
    resp = await client.post(
        f"{w.base}{number}/passages/{passage}/redact/", json={}, headers=await session_headers(client, w, "author")
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["quote_copies"]


async def _item_issue(client: AsyncClient, w: World, number: int, **selection: object) -> dict:
    body = {"text": "Rotate the vault code on Monday", **selection}
    resp = await call(client, w, "manager", "POST", f"{w.base}{number}/action-items/", json=body)
    assert resp.status_code == 201, resp.text
    item_id = resp.json()["id"]
    path = f"{w.base}{number}/action-items/{item_id}/issue/"
    resp = await call(client, w, "manager", "POST", path, json={"tracker_id": w.tracker_id})
    assert resp.status_code == 201, resp.text
    return {**resp.json(), "item_id": item_id}


async def _mark_decision(client: AsyncClient, w: World, number: int, parts: list[dict]) -> dict:
    body = {"title": "Rotate the vault code", "statement": "The code is rotated on Monday.", "parts": parts}
    resp = await call(client, w, "manager", "POST", f"{w.base}{number}/decisions/", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _rows(db: AsyncSession, **target: int) -> list[PassageQuoteCopy]:
    ((column, value),) = target.items()
    rows = await db.execute(
        select(PassageQuoteCopy)
        .where(getattr(PassageQuoteCopy, column) == value)
        .order_by(PassageQuoteCopy.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def _decision_id(db: AsyncSession, w: World, project_key: str, number: int) -> int:
    project_id = w.project.id if project_key == w.project.key else w.other.id
    found = await db.scalar(select(Decision.id).where(Decision.project_id == project_id, Decision.number == number))
    assert found is not None
    return int(found)


async def _join_other(db: AsyncSession, w: World) -> None:
    role = (await db.execute(select(Role).where(Role.name == "QCI Manager"))).scalar_one()
    await join(db, w.user("manager"), w.other, role)
    await db.commit()
    clear_role_cache(db)


def _refs(copies: dict, kind: str) -> list[tuple[str, str, str]]:
    return [(c["kind"], c["ref"], c["quote_copy"]) for c in copies[kind]]


async def test_an_issue_from_an_action_item_with_an_excerpt_is_listed_on_a_later_redaction(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _item_issue(client, world, number, parts=[{"from": 2, "to": 3}])
    [row] = await _rows(db_session, issue_id=made["issue_id"])
    assert row.quote_copy == "unknown" and row.copied_numbers == [2, 3] and row.link_id is None
    assert row.copied_parts == [{"from": 2, "to": 3, "span_start": None, "span_end": None}]

    # Unknown: any passage of the meeting lists it, also one the item was not taken from.
    copies = await _redact(client, world, number, 4)
    assert _refs(copies, "issues") == [("issue", made["issue_ref"], "unknown")]
    assert copies["decisions"] == [] and copies["hidden_count"] == 0


async def test_an_action_item_without_an_excerpt_is_recorded_also_before_a_transcript(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    typed = await _item_issue(client, world, number)
    [row] = await _rows(db_session, issue_id=typed["issue_id"])
    assert row.quote_copy == "unknown" and row.copied_numbers == [] and row.copied_parts is None
    assert _refs(await _redact(client, world, number, 1), "issues") == [("issue", typed["issue_ref"], "unknown")]

    # A meeting without a transcript yet: one imported later may hold the typed words.
    bare = await _meeting(client, world, transcript=False)
    plain = await _item_issue(client, world, bare)
    [row] = await _rows(db_session, issue_id=plain["issue_id"])
    assert row.quote_copy == "unknown" and row.copied_numbers == []
    resp = await import_transcript(client, world, bare, *CUES)
    assert resp.status_code == 201, resp.text
    assert _refs(await _redact(client, world, bare, 2), "issues") == [("issue", plain["issue_ref"], "unknown")]


async def test_the_issue_record_outlives_its_action_item(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _item_issue(client, world, number, parts=[{"from": 2}])
    resp = await call(client, world, "manager", "DELETE", f"{world.base}{number}/action-items/{made['item_id']}/")
    assert resp.status_code == 204, resp.text
    assert len(await _rows(db_session, issue_id=made["issue_id"])) == 1
    assert _refs(await _redact(client, world, number, 2), "issues") == [("issue", made["issue_ref"], "unknown")]


async def test_a_decision_marked_from_a_selection_is_listed_next_to_the_issues(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    decision = await _mark_decision(client, world, number, [{"from": 2}])
    issue = await _item_issue(client, world, number, parts=[{"from": 3}])
    [row] = await _rows(db_session, decision_id=await _decision_id(db_session, world, world.project.key, 1))
    assert row.quote_copy == "unknown" and row.copied_numbers == [2] and row.issue_id is None

    copies = await _redact(client, world, number, 1)
    assert _refs(copies, "decisions") == [("decision", decision["ref"], "unknown")]
    assert decision["ref"] == f"decision:{world.project.key}/1"
    assert copies["decisions"][0]["title"] == "Rotate the vault code"
    assert copies["decisions"][0]["url"].endswith(f"/projects/{world.project.key}/decisions/1/")
    assert _refs(copies, "issues") == [("issue", issue["issue_ref"], "unknown")]


async def test_a_decision_the_redactor_may_not_read_is_only_counted(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _join_other(db_session, world)
    number = await _meeting(client, world)
    # Recorded in the other project with a passage of this meeting as its source (made into an excerpt).
    body = {
        "title": "Rotate the vault code",
        "statement": "The vendor code is rotated.",
        "source": f"meeting:{world.project.key}/{number}#p2",
    }
    resp = await call(client, world, "manager", "POST", f"/api/v1/projects/{world.other.key}/decisions/", json=body)
    assert resp.status_code == 201, resp.text
    [row] = await _rows(db_session, decision_id=await _decision_id(db_session, world, world.other.key, 1))
    assert row.copied_numbers == [2]

    copies = await _redact(client, world, number, 3)
    assert copies["decisions"] == [] and copies["issues"] == [] and copies["hidden_count"] == 1
    assert world.other.key not in str(copies)


async def test_a_deleted_decision_takes_its_record_with_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    decision = await _mark_decision(client, world, number, [{"from": 2}])
    decision_id = await _decision_id(db_session, world, world.project.key, decision["number"])
    resp = await call(client, world, "manager", "DELETE", f"{_decisions(world)}{decision['number']}/")
    assert resp.status_code == 204, resp.text
    assert await _rows(db_session, decision_id=decision_id) == []
    copies = await _redact(client, world, number, 2)
    assert copies == {"issues": [], "decisions": [], "hidden_count": 0}


async def test_an_update_that_gives_a_decision_a_passage_source_records_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    resp = await call(
        client, world, "manager", "POST", _decisions(world), json={"title": "Typed", "statement": "No source yet."}
    )
    assert resp.status_code == 201, resp.text
    made = resp.json()
    decision_id = await _decision_id(db_session, world, world.project.key, made["number"])
    assert await _rows(db_session, decision_id=decision_id) == []

    patch = {"lock_version": made["lock_version"], "source": f"meeting:{world.project.key}/{number}#p3"}
    resp = await call(client, world, "manager", "PATCH", f"{_decisions(world)}{made['number']}/", json=patch)
    assert resp.status_code == 200, resp.text
    [row] = await _rows(db_session, decision_id=decision_id)
    assert row.copied_numbers == [3]
    assert _refs(await _redact(client, world, number, 1), "decisions") == [("decision", made["ref"], "unknown")]


async def test_later_updates_of_a_decisions_source_keep_its_records(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    source = f"meeting:{world.project.key}/{number}#p2"
    body = {"title": "Rotate the vault code", "statement": "Rotated on Monday.", "source": source}
    resp = await call(client, world, "manager", "POST", _decisions(world), json=body)
    assert resp.status_code == 201, resp.text
    made = resp.json()
    path = f"{_decisions(world)}{made['number']}/"
    decision_id = await _decision_id(db_session, world, world.project.key, made["number"])

    async def patch(changes: dict) -> None:
        current = (await call(client, world, "manager", "GET", path)).json()
        resp = await call(
            client, world, "manager", "PATCH", path, json={"lock_version": current["lock_version"], **changes}
        )
        assert resp.status_code == 200, resp.text

    await patch({"source": source})  # the same passage keeps its excerpt: no second record
    assert [r.copied_numbers for r in await _rows(db_session, decision_id=decision_id)] == [[2]]
    await patch({"source": f"meeting:{world.project.key}/{number}#p4"})  # a new excerpt: recorded too
    assert [r.copied_numbers for r in await _rows(db_session, decision_id=decision_id)] == [[2], [4]]
    await patch({"source": None})  # the words may still be in it: the records stay
    assert len(await _rows(db_session, decision_id=decision_id)) == 2
    assert _refs(await _redact(client, world, number, 1), "decisions") == [("decision", made["ref"], "unknown")]


async def test_the_history_tab_names_the_decisions_too(client: AsyncClient, world: World) -> None:
    number = await _meeting(client, world)
    decision = await _mark_decision(client, world, number, [{"from": 2}])
    await _redact(client, world, number, 2)
    cookies = {"access_token": _make_access_token(world.user("author"), get_settings())}
    page = await client.get(f"/projects/{world.project.key}/meetings/{number}/?tab=history", cookies=cookies)
    assert page.status_code == 200
    assert 'data-kind="decision"' in page.text and decision["ref"] in page.text
