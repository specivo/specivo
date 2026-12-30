"""What somebody does with a request is about the request they saw, not about what it has become since.

A client writes on while somebody reads, and other staff work on the same
list: an issue copies only messages that were shown, and every action on a
request that changed meanwhile is refused (409).
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.models.issue import Issue
from specivo.models.passage_quote_copy import PassageQuoteCopy
from specivo.services import request_pages
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_page_world import view
from tests.integration.ingest_world import conversation_of, sent
from tests.integration.meeting_world import World, add_issue, call
from tests.integration.request_page_world import get, inbox_url, row
from tests.integration.request_world import (
    act,
    build_request_world,
    client_says,
    in_chat,
    link_to,
    listed,
    one_request,
    staff_says,
    with_staff,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

SHOWN = "The gate stays shut"
MARKER = "The code is 7731"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    world = await build_request_world(db_session, "RAS")
    world.project.is_public = False
    await db_session.commit()
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


def _new(world: World, **fields: object) -> dict:
    return {"subject": "Open the gate", "tracker_id": world.tracker_id, "copy_quote": True, **fields}


async def _description(db: AsyncSession, made: dict) -> str:
    return await db.scalar(select(Issue.description).where(Issue.id == made["issue_id"])) or ""


async def _mark(client: AsyncClient, db: AsyncSession, world: World, source: dict, number: int) -> dict:
    url = await in_chat(db, world, source, f"passages/{number}/request/")
    marked = await call(client, world, "author", "POST", url)
    assert marked.status_code == 200, marked.text
    return marked.json()


async def _versions(client: AsyncClient, db: AsyncSession, world: World, source: dict) -> dict[int, int]:
    url = await in_chat(db, world, source, "passages/")
    items = (await call(client, world, "author", "GET", url)).json()["items"]
    return {item["number"]: item["lock_version"] for item in items}


# ---------------------------------------------------------------------------
# What an issue copies
# ---------------------------------------------------------------------------


async def test_an_issue_of_one_message_of_a_burst_holds_only_that_message(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await one_request(client, world, source, SHOWN, MARKER, "Thanks")
    request = await _mark(client, db_session, world, source, 1)
    assert (request["first_number"], request["last_number"]) == (1, 3)
    made = await act(client, world, "author", request, "issue", **_new(world, numbers=[1]))
    assert made.status_code == 201 and made.json()["quote_copied"] is True, made.text
    assert await _description(db_session, made.json()) == f"> {SHOWN}"
    # The issue is about that message, and so is the record of the copy.
    links = await in_chat(db_session, world, source, "links/")
    [link] = (await call(client, world, "author", "GET", links)).json()
    assert link["numbers"] == [1]
    copied = select(PassageQuoteCopy.copied_numbers).where(PassageQuoteCopy.issue_id == made.json()["issue_id"])
    assert await db_session.scalar(copied) == [1]
    assert made.json()["request"]["status"] == "linked"


async def test_words_of_several_messages_are_copied_only_when_they_are_named(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, SHOWN, MARKER)
    asked = await act(client, world, "author", request, "issue", **_new(world))
    assert (asked.status_code, asked.json()["errors"][0]["field"]) == (422, "numbers"), asked.text
    assert "(1, 2)" in asked.text and "7731" not in asked.text
    # The default of a chat open to the project copies nothing unseen either.
    row = await conversation_of(db_session, source)
    assert row is not None
    row.access = conversations.ACCESS_PROJECT
    await db_session.commit()
    assert (await act(client, world, "author", request, "issue", **_new(world, copy_quote=None))).status_code == 422
    for numbers in ([], [0], list(range(1, 52))):
        assert (await act(client, world, "author", request, "issue", **_new(world, numbers=numbers))).status_code == 422
    made = await act(client, world, "author", request, "issue", **_new(world, copy_quote=False))
    assert (made.status_code, made.json()["quote_copied"]) == (201, False)


@pytest.mark.parametrize("copy_quote", [True, False])
async def test_a_message_edited_since_it_was_read_makes_no_issue(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, copy_quote: bool
) -> None:
    """The version of the request does not tell: an edit is not a change of the request."""
    request = await one_request(client, world, source, SHOWN, "Thanks")
    read = await _versions(client, db_session, world, source)
    await sent(client, world, source, client_says("q1", 1, text=MARKER, version=1))
    [now] = await listed(client, world)
    assert now["lock_version"] == request["lock_version"]
    asked = _new(world, copy_quote=copy_quote, numbers=[2, 1], lock_version=now["lock_version"])
    late = await act(client, world, "author", request, "issue", **asked, versions=[read[2], read[1]])
    assert late.status_code == 409 and "7731" not in late.text, late.text
    assert await db_session.scalar(select(Issue.id).where(Issue.subject == "Open the gate")) is None
    fresh = await _versions(client, db_session, world, source)
    assert fresh[2] == read[2] and fresh[1] > read[1]
    made = await act(client, world, "author", request, "issue", **asked, versions=[fresh[2], fresh[1]])
    assert made.status_code == 201, made.text
    assert (MARKER in await _description(db_session, made.json())) is copy_quote


async def test_a_message_hidden_since_it_was_read_makes_no_issue(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Nothing would be copied, but the subject the dialog offered holds the words."""
    request = await one_request(client, world, source, SHOWN)
    read = await _versions(client, db_session, world, source)
    hide = await in_chat(db_session, world, source, "passages/1/redact/")
    hidden = await client.post(hide, json={}, headers=await browser_headers(client, world.user("author").login))
    assert hidden.status_code == 200, hidden.text
    client.cookies.clear()
    late = await act(client, world, "author", request, "issue", **_new(world, numbers=[1], versions=[read[1]]))
    assert late.status_code == 409, late.text


async def test_a_message_edited_since_it_was_read_becomes_no_request(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Else an issue that is refused for the same reason would leave an open request behind."""
    await sent(client, world, source, staff_says("s1", 1, text=SHOWN))
    read = await _versions(client, db_session, world, source)
    await sent(client, world, source, staff_says("s1", 1, text=MARKER, version=1))
    url = await in_chat(db_session, world, source, "passages/1/request/")
    late = await call(client, world, "author", "POST", url, json={"lock_version": read[1]})
    assert late.status_code == 409 and "7731" not in late.text, late.text
    assert await listed(client, world) == []
    assert (await call(client, world, "author", "POST", url, json={"version": 1})).status_code == 422
    fresh = await _versions(client, db_session, world, source)
    marked = await call(client, world, "author", "POST", url, json={"lock_version": fresh[1]})
    assert (marked.status_code, marked.json()["status"]) == (200, "open"), marked.text
    # Without a version it is marked as it is now, as before.
    again = await call(client, world, "author", "POST", url)
    assert again.json()["id"] == marked.json()["id"]


async def test_there_is_one_version_for_each_message(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, SHOWN)
    for fields in ({"versions": [1]}, {"numbers": [1], "versions": []}, {"numbers": [1], "versions": [1, 1]}):
        wrong = await act(client, world, "author", request, "issue", **_new(world, **fields))
        assert wrong.status_code == 422, fields


async def test_a_request_that_grew_is_not_the_one_that_was_shown(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, SHOWN)
    await sent(client, world, source, client_says("late", 5, text=MARKER))
    version = request["lock_version"]
    late = await act(client, world, "author", request, "issue", **_new(world, numbers=[1], lock_version=version))
    assert late.status_code == 409 and "7731" not in late.text
    assert await db_session.scalar(select(Issue.id).where(Issue.subject == "Open the gate")) is None
    [now] = await listed(client, world)
    made = await act(
        client, world, "author", request, "issue", **_new(world, numbers=[1], lock_version=now["lock_version"])
    )
    assert made.status_code == 201 and await _description(db_session, made.json()) == f"> {SHOWN}"


async def test_only_messages_of_the_request_can_be_named(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, SHOWN, MARKER)
    await sent(client, world, source, staff_says("s1", 8, text="Seen"), client_says("o1", 9, text="Another thing"))
    await sent(client, world, source, {"type": "delete", "external_id": "q2"})
    for numbers in ([4], [1, 4], [99], [2]):  # of another request, of nothing, and a deleted one
        refused = await act(client, world, "author", request, "issue", **_new(world, numbers=numbers))
        assert refused.status_code == 409, (numbers, refused.text)
    assert (await act(client, world, "author", request, "issue", **_new(world, numbers=[1]))).status_code == 201


# ---------------------------------------------------------------------------
# A request that changed meanwhile
# ---------------------------------------------------------------------------


async def test_linking_a_request_somebody_dismissed_is_refused(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    issue = await add_issue(db_session, world, "gate")
    await db_session.commit()
    request = await one_request(client, world, source, SHOWN)
    assert (await act(client, world, "author", request, "link", target="wiki:RAS/x")).status_code in (404, 422)
    assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    [now] = await listed(client, world)
    for known in (request, now):  # as it was, and dismissed as it is
        late = await act(client, world, "author", known, "link", target=issue.display_key)
        assert late.status_code == 409, late.text
    links = await in_chat(db_session, world, source, "links/")
    assert (await call(client, world, "author", "GET", links)).json() == []
    reopened = (await act(client, world, "author", now, "reopen")).json()
    linked = await act(client, world, "author", reopened, "link", target=issue.display_key)
    assert (linked.status_code, linked.json()["target_ref"]) == (201, issue.display_key)
    [now] = await listed(client, world)
    assert (now["status"], now["issue"]["ref"]) == ("linked", issue.display_key)


async def test_reopening_a_request_that_changed_is_refused(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, SHOWN)
    dismissed = (await act(client, world, "author", request, "dismiss", reason="Thanks only")).json()
    assert (await act(client, world, "author", request, "reopen")).status_code == 409
    url = f"/api/v1/projects/{world.project.key}/conversation-requests/{request['id']}/reopen/"
    assert (await call(client, world, "author", "POST", url)).status_code == 422
    assert (await act(client, world, "author", dismissed, "reopen")).json()["status"] == "open"


# ---------------------------------------------------------------------------
# What the pages show
# ---------------------------------------------------------------------------


async def test_the_issue_dialog_shows_every_message_it_copies(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    many = request_pages.SHOWN_MESSAGES + 2
    request = await one_request(client, world, source, *(f"Message {n}" for n in range(1, many + 1)))
    issue = (await get(client, world, "author", inbox_url(world, f"{request['id']}/dialog/issue/"))).text
    assert f'data-numbers="{",".join(str(n) for n in range(1, many + 1))}"' in issue
    assert f"Message {many}" in issue and f"Copy the {many} messages above into the issue" in issue
    link = (await get(client, world, "author", inbox_url(world, f"{request['id']}/dialog/link/"))).text
    assert f"Message {many}" not in link and "and 2 more messages" in link


async def test_what_is_not_counted_to_the_end_is_at_least_so_many(
    client: AsyncClient, world: World, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = await one_request(client, world, source, *(f"Message {n}" for n in range(1, 10)))
    dialog = inbox_url(world, f"{request['id']}/dialog/link/")
    for counted, said in ((9, "and 4 more messages"), (8, "and at least 3 more messages")):
        monkeypatch.setattr(request_pages, "COUNTED_MESSAGES", counted)
        assert said in (await get(client, world, "author", dialog)).text, counted


async def test_the_marks_are_those_of_the_messages_on_the_page(client: AsyncClient, world: World, source: dict) -> None:
    asked = [client_says(f"t{n}", n, thread=str(n), text=f"Question {n}") for n in range(1, 6)]
    await sent(client, world, source, *asked)
    fragment = (await view(client, world, "author", "chat/1/requests/?numbers=1,3")).text
    assert re.findall(r'data-for="(\d+)"', fragment) == ["1", "3"]
    assert "data-for" not in (await view(client, world, "author", "chat/1/requests/")).text


async def test_the_choice_to_copy_is_the_one_of_now(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await one_request(client, world, source, SHOWN)
    chat = await conversation_of(db_session, source)
    assert chat is not None

    async def box() -> tuple[bool, str]:
        page = await view(client, world, "author", "chat/1/issue-copying/")
        assert page.status_code == 200 and SHOWN not in page.text
        [field] = [line for line in page.text.splitlines() if 'name="copy_quote"' in line]
        return " checked" in field, page.text

    checked, text = await box()
    assert not checked and "open to its members only" in text
    chat.access = conversations.ACCESS_PROJECT
    await db_session.commit()
    assert (await box())[0]
    world.project.is_public = True
    await db_session.commit()
    checked, text = await box()
    assert not checked and "This project is public" in text


@pytest.mark.parametrize(
    ("public", "access", "ticked", "why"),
    [
        (False, conversations.ACCESS_PROJECT, True, ""),
        (False, conversations.ACCESS_MEMBERS, False, "This chat is open to its members only. "),
        (True, conversations.ACCESS_PROJECT, False, "This project is public. "),
        (True, conversations.ACCESS_MEMBERS, False, "This project is public. "),
    ],
)
async def test_every_box_that_copies_chat_words_says_who_will_read_them(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    public: bool,
    access: str,
    ticked: bool,
    why: str,
) -> None:
    """The dialog of a request, that of a message, and the part the latter reads anew; ticked only where it was."""
    request = await one_request(client, world, source, SHOWN)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    chat.access, world.project.is_public = access, public
    await db_session.commit()
    dialogs = [
        await get(client, world, "author", inbox_url(world, f"{request['id']}/dialog/issue/")),
        await view(client, world, "author", "chat/1/"),
        await view(client, world, "author", "chat/1/issue-copying/"),
    ]
    for page in dialogs:
        assert page.status_code == 200
        [box] = re.findall(r'<input[^>]* name="copy_quote"[^>]*>', page.text)
        assert (" checked" in box, " disabled" in box) == (ticked, False)
        [described_by] = re.findall(r'aria-describedby="([^" ]+)"', box)
        [said] = re.findall(rf'<p [^>]*\bid="{described_by}"[^>]*>(.*?)</p>', page.text, re.DOTALL)
        assert said.strip().startswith(f"{why}Everyone who can see the new issue will read the copied words."), said


async def test_a_box_that_copies_nothing_names_no_readers(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one_request(client, world, source, SHOWN)

    async def hides(*args: object) -> bool:
        return True

    monkeypatch.setattr(conversations, "has_redactions", hides)
    page = (await view(client, world, "author", "chat/1/issue-copying/")).text
    assert " disabled" in page and "was hidden" in page and "will read the copied words" not in page


async def test_the_filter_lists_chats_only(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    source = await with_staff(client, db_session, world)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    chats = inbox_url(world, "chats/")
    assert [c["id"] for c in (await get(client, world, "author", chats)).json()] == [chat.number]
    mail = conversations.Conversation(
        kind=conversations.KIND_EMAIL,
        project_id=world.project.id,
        number=1,
        title="Mail",
        access=conversations.ACCESS_PROJECT,
        status="active",
    )
    db_session.add(mail)
    await db_session.commit()
    assert [c["name"] for c in (await get(client, world, "author", chats)).json()] == [chat.title]


async def test_the_rows_carry_the_version_an_action_sends(client: AsyncClient, world: World, source: dict) -> None:
    request = await one_request(client, world, source, SHOWN)
    dismissed = (await act(client, world, "author", request, "dismiss")).json()
    page = (await get(client, world, "author", inbox_url(world, "?tab=resolved"))).text
    assert f'data-version="{dismissed["lock_version"]}"' in row(page, request["id"])


async def test_a_message_can_still_be_linked_by_itself(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """The menu of a message links the message, whatever became of its request."""
    issue = await add_issue(db_session, world, "gate")
    await db_session.commit()
    request = await one_request(client, world, source, SHOWN)
    assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    assert (await link_to(client, db_session, world, source, 1, issue.display_key)).status_code == 201
    assert (await listed(client, world))[0]["status"] == "dismissed"
