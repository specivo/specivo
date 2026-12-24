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
from specivo.models.meeting import Meeting
from specivo.models.passage_quote_copy import PassageQuoteCopy
from specivo.models.role import Role
from specivo.services import passage_link_service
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


async def _copies(db: AsyncSession, issue_id: int) -> list[PassageQuoteCopy]:
    rows = await db.execute(
        select(PassageQuoteCopy)
        .where(PassageQuoteCopy.issue_id == issue_id)
        .order_by(PassageQuoteCopy.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


def _shape(row: PassageQuoteCopy) -> tuple:
    return (row.quote_copy, list(row.copied_numbers), row.copied_parts, row.link_id, row.created_at)


def _refs(out: dict) -> list[str]:
    return [c["ref"] for c in out["quote_copies"]["issues"]]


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
    [row] = await _copies(db_session, copied["issue_id"])
    assert row.quote_copy == "copied" and row.link_id == copied["link"]["id"]
    assert row.copied_numbers == [2, 3]
    assert row.copied_parts == [{"from": 2, "to": 3, "span_start": None, "span_end": None}]

    # Without the quote the issue is still recorded: its subject and description are the caller's words.
    plain = await _issue(client, world, number, [{"from": 4}], copy_quote=False)
    assert plain["quote_copied"] is False and plain["quote_not_copied_reason"] == "not_requested"
    assert plain["link"]["quote_copy"] == "unknown"
    [row] = await _copies(db_session, plain["issue_id"])
    assert row.quote_copy == "unknown" and row.copied_numbers == [4]


@pytest.mark.parametrize(
    ("subject", "description"),
    [
        ("Follow-up: Write it down and we rotate it on Monday", None),  # a prefix before the words
        ("The vendor code for the staging vault is … Write it down", None),  # a prefill of two parts
        ("Rotate the code", "Nok said the code is Saffron Hall."),  # the words in the description
        ("Rotate the code", None),  # only a typed title
    ],
)
async def test_every_issue_made_from_a_selection_without_the_quote_is_an_unknown_copy(
    client: AsyncClient, world: World, db_session: AsyncSession, subject: str, description: str | None
) -> None:
    number = await _meeting(client, world)
    extra = {"description": description} if description else {}
    made = await _issue(client, world, number, [{"from": 2}, {"from": 3}], copy_quote=False, subject=subject, **extra)
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "unknown" and row.copied_numbers == [2, 3]
    # Unknown: any redaction of the meeting lists it, also of a passage it was not made from.
    assert _refs(await _redact(client, world, number, 1)) == [made["issue_ref"]]


async def test_redacting_a_copied_passage_lists_visible_issues_and_counts_hidden_ones(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _join_other(db_session, world)
    number = await _meeting(client, world)
    here = await _issue(client, world, number, [{"from": 2, "to": 3}], copy_quote=True)
    elsewhere = await _issue(client, world, number, [{"from": 3}], copy_quote=True, project_key=world.other.key)
    assert elsewhere["issue_ref"].startswith(f"{world.other.key}-")
    typed = await _issue(client, world, number, [{"from": 4}], copy_quote=False)  # may hold words: unknown

    # Passage 3 is in the copied range but not its first passage; the redaction goes through at once.
    out = await _redact(client, world, number, 3)
    assert out["passages"][0]["text"] == "[redacted]"
    copies = out["quote_copies"]
    assert [(c["ref"], c["quote_copy"]) for c in copies["issues"]] == [
        (here["issue_ref"], "copied"),
        (typed["issue_ref"], "unknown"),
    ]
    assert copies["issues"][0]["title"] == "Rotate the vault code"
    assert copies["hidden_count"] == 1  # the issue of the other project, which the author may not see
    assert world.other.key not in str(copies)
    # Nothing in the issues changed: the copy is still there for someone to edit.
    issue = await db_session.get(Issue, here["issue_id"], populate_existing=True)
    assert issue is not None and LATER in (issue.description or "")

    # A passage no copied quote names lists only the unknown copy.
    assert _refs(await _redact(client, world, number, 1)) == [typed["issue_ref"]]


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


async def test_a_copied_passage_merged_into_another_is_still_found(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 3}], copy_quote=True)
    merged = await call(
        client, world, "author", "POST", f"{world.base}{number}/passages/2/merge/", json={"force": True}
    )
    assert merged.status_code == 200, merged.text
    # Passage 3's words now live in passage 2; the copy naming 3 may hold any passage now.
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "unknown"
    assert _refs(await _redact(client, world, number, 2)) == [made["issue_ref"]]


async def test_a_copy_of_the_first_merged_passage_stays_copied(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    merged = await call(
        client, world, "author", "POST", f"{world.base}{number}/passages/2/merge/", json={"force": True}
    )
    assert merged.status_code == 200, merged.text
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "copied"
    assert _refs(await _redact(client, world, number, 1)) == []


async def test_a_meeting_with_a_redaction_copies_only_the_anchor(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    await _redact(client, world, number, 4)

    for asked in (True, False, None):  # whatever the box says
        extra = {"copy_quote": asked} if asked is not None else {}
        made = await _issue(client, world, number, [{"from": 2}], **extra)
        assert made["quote_copied"] is False and made["quote_not_copied_reason"] == "meeting_has_redactions"
        assert made["link"]["link_type"] == "created_from" and made["link"]["quote_copy"] == "unknown"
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
    record = [_shape(row) for row in await _copies(db_session, made["issue_id"])]
    first = await _redact(client, world, number, 2)
    assert [c["ref"] for c in first["quote_copies"]["issues"]] == [made["issue_ref"]]

    redactions = (await call(client, world, "author", "GET", f"{world.base}{number}/redactions/")).json()["items"]
    undo = await client.post(
        f"{world.base}{number}/redactions/{redactions[0]['id']}/undo/",
        json={"confirm": True},
        headers=await session_headers(client, world, "admin"),
    )
    assert undo.status_code == 200, undo.text
    assert [_shape(row) for row in await _copies(db_session, made["issue_id"])] == record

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


async def test_the_record_outlives_an_unlink_and_goes_with_its_issue(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    kept = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    gone = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    resp = await call(client, world, "manager", "DELETE", f"{world.base}{number}/passage-links/{kept['link']['id']}/")
    assert resp.status_code == 204, resp.text
    [row] = await _copies(db_session, kept["issue_id"])
    assert row.link_id is None and row.quote_copy == "copied"
    issue = await db_session.get(Issue, gone["issue_id"])
    assert issue is not None
    await db_session.delete(issue)
    await db_session.commit()

    # The unlinked issue still holds the words and is listed; the deleted one holds nothing any more.
    assert _refs(await _redact(client, world, number, 2)) == [kept["issue_ref"]]


async def test_a_replaced_transcript_makes_its_copies_unknown_and_any_redaction_lists_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    forced = await import_transcript(client, world, number, ("Alex Kim", "A new first line."), force_links="true")
    assert forced.status_code == 201, forced.text
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "unknown" and row.link_id is None  # the link went with the passages

    first = min(await passages(client, world, number))
    out = await _redact(client, world, number, first)
    assert out["quote_copies"]["issues"] == [
        {"kind": "issue", "ref": made["issue_ref"], "title": "Rotate the vault code",
         "url": out["quote_copies"]["issues"][0]["url"], "quote_copy": "unknown"}
    ]  # fmt: skip


async def test_an_unknown_copy_matches_any_passage_whatever_its_numbers(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 4}], copy_quote=False)
    meeting = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting is not None
    # As migration 0179 writes them: the numbers are what the excerpt covers now, not what was copied.
    db_session.add(
        PassageQuoteCopy(
            conversation_id=meeting.conversation_id,
            issue_id=made["issue_id"],
            link_id=made["link"]["id"],
            quote_copy="unknown",
            copied_numbers=[4],
        )
    )
    await db_session.commit()
    out = await _redact(client, world, number, 1)
    assert [(c["ref"], c["quote_copy"]) for c in out["quote_copies"]["issues"]] == [(made["issue_ref"], "unknown")]


async def test_deleting_the_meeting_deletes_its_copies_records(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{number}/")
    assert resp.status_code == 204, resp.text
    assert await _copies(db_session, made["issue_id"]) == []
    assert await db_session.get(Issue, made["issue_id"], populate_existing=True) is not None


async def test_deleting_a_copied_passage_keeps_the_copy_listed(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    resp = await call(client, world, "manager", "DELETE", f"{world.base}{number}/passage-links/{made['link']['id']}/")
    assert resp.status_code == 204, resp.text
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 204, resp.text
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "unknown"
    assert _refs(await _redact(client, world, number, 4)) == [made["issue_ref"]]


async def test_an_appended_import_keeps_the_copy_listed(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    resp = await import_transcript(client, world, number, ("Alex Kim", "One more line."), mode="append")
    assert resp.status_code == 201, resp.text
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "unknown"
    assert _refs(await _redact(client, world, number, 1)) == [made["issue_ref"]]


async def test_a_cut_quote_with_a_description_counts_every_selected_passage(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The quote is cut inside passage 2, so the words of 3 and 4 are not copied; the caller's description may hold them.
    monkeypatch.setattr(passage_link_service, "COPIED_QUOTE_MAX_CHARS", 20)
    number = await _meeting(client, world)
    made = await _issue(
        client, world, number, [{"from": 2, "to": 4}], copy_quote=True, description="Nok agreed to rotate it."
    )
    assert made["quote_copied"] is True
    issue = await db_session.get(Issue, made["issue_id"], populate_existing=True)
    assert issue is not None and "Monday" not in (issue.description or "")
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "copied" and row.copied_numbers == [2, 3, 4]
    assert made["link"]["quote_copy"] == "copied"
    assert _refs(await _redact(client, world, number, 4)) == [made["issue_ref"]]


async def test_deleting_a_passage_the_copy_does_not_name_keeps_it_copied(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/4/")
    assert resp.status_code == 204, resp.text
    [row] = await _copies(db_session, made["issue_id"])
    assert row.quote_copy == "copied"
    assert _refs(await _redact(client, world, number, 1)) == []


async def test_an_issue_created_after_a_redaction_is_listed_by_the_next(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    await _redact(client, world, number, 4)
    made = await _issue(client, world, number, [{"from": 2}], copy_quote=True)
    assert made["quote_copied"] is False
    assert _refs(await _redact(client, world, number, 1)) == [made["issue_ref"]]
    page = await client.get(
        f"/projects/{world.project.key}/meetings/{number}/?tab=history",
        cookies={"access_token": _make_access_token(world.user("author"), get_settings())},
    )
    assert page.status_code == 200 and made["issue_ref"] in page.text
