"""Quotes copied into issues: recorded, listed by a redaction, and never made in a redacted meeting.

Readers of ``meeting_world`` (prefix ``QCP``): ``manager`` creates issues from
passages (here and, once it joins, in project ``QCPB``); ``author`` redacts in
a browser session and sees the issues of ``QCP`` only; ``admin`` undoes a
redaction. The meeting page is read with a session cookie, as a browser does.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.role import Role
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.meeting_world import World, build_world, call, create_meeting, join
from tests.integration.passage_link_helpers import import_transcript, passages, session_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "The vendor code for the staging vault is Saffron Hall."),
    ("Alex Kim", "Write it down and we rotate it on Monday."),
    ("Nok Sriwan", "Agreed."),
)
PHRASE = "Saffron Hall"
LATER = "rotate it on Monday"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "QCP")


async def _meeting(client: AsyncClient, w: World) -> int:
    number = int((await create_meeting(client, w))["number"])
    resp = await import_transcript(client, w, number, *CUES)
    assert resp.status_code == 201, resp.text
    return number


async def _issue(client: AsyncClient, w: World, number: int, parts: list[dict], **extra: object) -> dict:
    body = {"subject": "Rotate the vault code", "tracker_id": w.tracker_id, "parts": parts, **extra}
    resp = await call(client, w, "manager", "POST", f"{w.base}{number}/excerpt-issue/", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _redact(client: AsyncClient, w: World, number: int, passage: int) -> dict:
    resp = await client.post(
        f"{w.base}{number}/passages/{passage}/redact/", json={}, headers=await session_headers(client, w, "author")
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _link_row(db: AsyncSession, link_id: int) -> PassageLink:
    row = await db.scalar(
        select(PassageLink).where(PassageLink.id == link_id).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _join_other(db: AsyncSession, w: World) -> None:
    role = (await db.execute(select(Role).where(Role.name == "QCP Manager"))).scalar_one()
    await join(db, w.user("manager"), w.other, role)
    await db.commit()
    clear_role_cache(db)


async def test_a_copy_is_recorded_with_its_passages_and_range(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    copied = await _issue(client, world, number, [{"from": 2, "to": 3}], copy_quote=True)
    assert copied["quote_copied"] is True and copied["quote_not_copied_reason"] is None
    assert copied["link"]["quote_copy"] == "copied"
    row = await _link_row(db_session, copied["link"]["id"])
    assert row.quote_copy == "copied" and row.quote_copied_at is not None
    assert row.copied_numbers == [2, 3]
    assert row.copied_parts == [{"from": 2, "to": 3, "span_start": None, "span_end": None}]

    plain = await _issue(client, world, number, [{"from": 4}], copy_quote=False)
    assert plain["quote_copied"] is False and plain["quote_not_copied_reason"] == "not_requested"
    assert plain["link"]["quote_copy"] is None
    row = await _link_row(db_session, plain["link"]["id"])
    assert (row.quote_copy, row.copied_numbers, row.copied_parts, row.quote_copied_at) == (None, None, None, None)


async def test_redacting_a_copied_passage_lists_visible_issues_and_counts_hidden_ones(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _join_other(db_session, world)
    number = await _meeting(client, world)
    here = await _issue(client, world, number, [{"from": 2, "to": 3}], copy_quote=True)
    elsewhere = await _issue(client, world, number, [{"from": 3}], copy_quote=True, project_key=world.other.key)
    assert elsewhere["issue_ref"].startswith(f"{world.other.key}-")
    await _issue(client, world, number, [{"from": 3}], copy_quote=False)  # holds no copy: never listed

    # Passage 3 is in the copied range but not its first passage; the redaction goes through at once.
    out = await _redact(client, world, number, 3)
    assert out["passages"][0]["text"] == "[redacted]"
    copies = out["quote_copies"]
    assert [c["ref"] for c in copies["issues"]] == [here["issue_ref"]]
    assert copies["issues"][0]["title"] == "Rotate the vault code" and copies["issues"][0]["quote_copy"] == "copied"
    assert copies["hidden_count"] == 1  # the issue of the other project, which the author may not see
    assert world.other.key not in str(copies)
    # Nothing in the issues changed: the copy is still there for someone to edit.
    issue = await db_session.get(Issue, here["issue_id"], populate_existing=True)
    assert issue is not None and LATER in (issue.description or "")

    # A passage nobody copied lists nothing.
    assert (await _redact(client, world, number, 1))["quote_copies"] == {"issues": [], "hidden_count": 0}


async def test_a_copied_passage_split_later_is_still_found(client: AsyncClient, world: World) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    two = (await passages(client, world, number))[2]
    cut = two["text"].index("Saffron")
    split = await client.post(
        f"{world.base}{number}/passages/2/split/",
        json={"at": cut, "lock_version": two["lock_version"]},
        headers=await session_headers(client, world, "author"),
    )
    assert split.status_code == 200, split.text
    second = max(p["number"] for p in split.json()["passages"])
    assert second != 2

    out = await _redact(client, world, number, second)
    assert [c["ref"] for c in out["quote_copies"]["issues"]] == [made["issue_ref"]]


async def test_a_meeting_with_a_redaction_copies_only_the_anchor(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    await _redact(client, world, number, 4)

    for asked in (True, None):
        made = await _issue(client, world, number, [{"from": 2}], **({"copy_quote": asked} if asked else {}))
        assert made["quote_copied"] is False and made["quote_not_copied_reason"] == "meeting_has_redactions"
        assert made["link"]["link_type"] == "created_from" and made["link"]["quote_copy"] is None
        issue = await db_session.get(Issue, made["issue_id"])
        assert issue is not None
        assert issue.description == f"meeting:{world.project.key}/{number}#p2"
        assert PHRASE not in (issue.description or "")

    # In another project the anchor would name this one: the description stays as given.
    await _join_other(db_session, world)
    made = await _issue(
        client, world, number, [{"from": 2}], copy_quote=True, project_key=world.other.key, description="Follow up."
    )
    assert made["quote_not_copied_reason"] == "meeting_has_redactions"
    issue = await db_session.get(Issue, made["issue_id"])
    assert issue is not None and issue.description == "Follow up."


async def test_an_undo_leaves_the_record_and_the_next_redaction_lists_the_same_issues(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2, "to": 3}], copy_quote=True)
    before = await _link_row(db_session, made["link"]["id"])
    record = (before.quote_copy, list(before.copied_numbers or []), before.copied_parts, before.quote_copied_at)
    first = await _redact(client, world, number, 2)
    assert [c["ref"] for c in first["quote_copies"]["issues"]] == [made["issue_ref"]]

    redactions = (await call(client, world, "author", "GET", f"{world.base}{number}/redactions/")).json()["items"]
    undo = await client.post(
        f"{world.base}{number}/redactions/{redactions[0]['id']}/undo/",
        json={"confirm": True},
        headers=await session_headers(client, world, "admin"),
    )
    assert undo.status_code == 200, undo.text
    after = await _link_row(db_session, made["link"]["id"])
    assert (after.quote_copy, list(after.copied_numbers or []), after.copied_parts, after.quote_copied_at) == record

    again = await _redact(client, world, number, 2)
    assert again["quote_copies"] == first["quote_copies"]


async def test_the_history_tab_lists_the_copies_to_reviewers_only(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _join_other(db_session, world)
    number = await _meeting(client, world)
    here = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    await _issue(client, world, number, [{"from": 2}], copy_quote=True, project_key=world.other.key)
    url = f"/projects/{world.project.key}/meetings/{number}/?tab=history"

    def cookies(who: str) -> dict[str, str]:
        return {"access_token": _make_access_token(world.user(who), get_settings())}

    page = await client.get(url, cookies=cookies("author"))
    assert page.status_code == 200 and 'data-testid="history-quote-copies"' not in page.text  # nothing redacted yet

    await _redact(client, world, number, 2)
    page = await client.get(url, cookies=cookies("author"))
    assert page.status_code == 200
    assert 'data-testid="history-quote-copies"' in page.text and here["issue_ref"] in page.text
    assert 'data-testid="history-quote-copies-hidden"' in page.text and world.other.key + "-" not in page.text
    # A reader who may not review the transcript gets no list.
    viewer = await client.get(url, cookies=cookies("member"))
    assert viewer.status_code == 200 and 'data-testid="history-quote-copies"' not in viewer.text

    # The issue dialog of a redacted meeting offers no copy.
    transcript = await client.get(f"/projects/{world.project.key}/meetings/{number}/", cookies=cookies("manager"))
    assert 'data-testid="issue-copy-redacted"' in transcript.text
