"""Writes that take a ref or an id somebody may type: a hidden chat's is answered like one that does not exist.

The writes on a chat itself are swept in ``test_conversation_leaks.py``. Here are those of other areas
(``chat_leak_elsewhere.REF_WRITES``), sent by the readers of ``chat_leak_world`` who are not in the chat: links and
suggestions with a chat as one end, the check of cited refs, the people of the directory, the inbox and a used connect
code. The last three also work for somebody inside, so the refusals are not those of a broken request.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.source import ConnectCode
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_leak_world import MARKERS, READERS, REDACTED, ChatLeakWorld, build_chat_leak_world
from tests.integration.chat_leak_writes import fingerprint
from tests.integration.conversation_search_world import meeting_with
from tests.integration.leak_harness import MISSING_NUMBER, as_read, report, steady
from tests.integration.leak_mcp_harness import answer, keyed, tool
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

OUTSIDE = tuple(r for r in keyed(READERS) if not r.may_open)
#: With every right in the project but the chat.
FEW = ("manager", "agent_for_manager", "issues_only")


@pytest.fixture
async def chats(
    client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard, steady_readings: None
) -> ChatLeakWorld:
    return await build_chat_leak_world(client, db_session)


def _link(ref: str, cw: ChatLeakWorld) -> dict[str, str]:
    return {"source": cw.ids["issue"], "target": ref, "link_type": "see_also"}


def _link_back(ref: str, cw: ChatLeakWorld) -> dict[str, str]:
    return {"source": ref, "target": cw.ids["issue"], "link_type": "see_also"}


def _suggestion(ref: str, cw: ChatLeakWorld) -> dict[str, str]:
    return {"ref": cw.ids["issue"], "other_ref": ref}


REF_POSTS = (
    ("/api/v1/refs/resolve/", lambda ref, _cw: {"refs": [ref]}),
    ("/api/v1/links/", _link),
    ("/api/v1/links/", _link_back),
    ("/api/v1/link-suggestions/accept/", _suggestion),
    ("/api/v1/link-suggestions/dismiss/", _suggestion),
)


def _told(cw: ChatLeakWorld, text: str) -> list[str]:
    """What the answer tells of the chat; the ref may be the caller's own words."""
    body = as_read(text).casefold()
    return [m for m in (*cw.forbidden, REDACTED) if m.casefold() in body and m != cw.item_ref]


def _same(mine: str, theirs: str, cw: ChatLeakWorld) -> bool:
    return steady(mine).replace(cw.item_ref, "REF") == steady(theirs).replace(_nowhere(cw), "REF")


def _nowhere(cw: ChatLeakWorld) -> str:
    return f"chat:{cw.key}/{MISSING_NUMBER}"


async def test_a_ref_of_a_hidden_chat_is_like_one_of_no_chat(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    before = await fingerprint(db_session)
    problems = []
    for reader in OUTSIDE:
        for url, body in REF_POSTS:
            hidden = await call(client, chats.world, reader.who, "POST", url, json=body(chats.item_ref, chats))
            missing = await call(client, chats.world, reader.who, "POST", url, json=body(_nowhere(chats), chats))
            where = f"{url} as {reader.name}: {hidden.status_code} {hidden.text[:160]!r}"
            if hidden.status_code != missing.status_code or not _same(hidden.text, missing.text, chats):
                problems.append(f"{where} vs {missing.status_code} {missing.text[:160]!r}")
            if told := _told(chats, hidden.text):
                problems.append(f"{where}: LEAK of {told}")
    after = await fingerprint(db_session)
    assert not problems, report(problems)
    assert before == after
    inside = await call(client, chats.world, "author", "POST", REF_POSTS[0][0], json={"refs": [chats.item_ref]})
    assert inside.json()["items"][0]["visible"] is True


async def test_the_forms_of_the_links_block_say_no_more(client: AsyncClient, chats: ChatLeakWorld) -> None:
    health = f"/projects/{chats.key}/knowledge-health/?rule="
    forms: tuple[tuple[str, dict[str, str]], ...] = (
        ("/partials/links/typed/", {"op": "add", "link_type": "see_also"}),
        ("/partials/link-suggestions/", {"op": "accept", "link_type": "see_also"}),
        (f"/partials/issues/{chats.ids['issue']}/docs-hint/", {"op": "link"}),
        (health + "resolved_without_docs", {"op": "link", "subject_ref": chats.ids["issue"]}),
        (health + "decision_without_issue", {"op": "no_implementation"}),
    )
    problems = []
    for who in ("manager", "issues_only"):
        headers = await browser_headers(client, chats.users[who].login)
        for url, form in forms:
            answers = []
            for ref in (chats.item_ref, _nowhere(chats)):
                data = {**form, "ref": chats.ids["issue"], "other_ref": ref, "page_ref": ref}
                data = {"subject_ref": ref, **data}
                answers.append(await client.post(url, data=data, headers=headers))
            hidden, missing = answers
            assert hidden.status_code < 500, hidden.text
            if hidden.status_code != missing.status_code or not _same(hidden.text, missing.text, chats):
                problems.append(f"{url} as {who}: {hidden.text[:200]!r} vs {missing.text[:200]!r}")
            if told := _told(chats, hidden.text):
                problems.append(f"{url} as {who}: LEAK of {told}")
    assert not problems, report(problems)


async def test_the_same_links_can_be_made_between_visible_items(client: AsyncClient, chats: ChatLeakWorld) -> None:
    """So that the refusals above are about the chat and not about the request."""
    page = f"wiki:{chats.key}/{chats.ids['wiki']}"
    for body in (_link, _link_back):
        made = await call(client, chats.world, "manager", "POST", "/api/v1/links/", json=body(page, chats))
        assert made.status_code == 201, made.text
        gone = await call(client, chats.world, "manager", "DELETE", f"/api/v1/links/{made.json()['id']}/")
        assert gone.status_code == 204, gone.text
    data = {"op": "add", "link_type": "see_also", "ref": chats.ids["issue"], "other_ref": page}
    headers = await browser_headers(client, chats.users["manager"].login)
    shown = await client.post("/partials/links/typed/", data=data, headers=headers)
    again = await call(client, chats.world, "manager", "POST", "/api/v1/links/", json=_link(page, chats))
    assert (shown.status_code, again.status_code) == (200, 422), again.text


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_the_link_tools_answer_like_for_no_chat(db_session: AsyncSession, chats: ChatLeakWorld) -> None:
    calls: tuple[tuple[str, dict[str, Any]], ...] = (
        ("specivo_link", {"op": "add", "link_type": "see_also"}),
        ("specivo_link", {"op": "remove"}),
        ("specivo_link_suggestion", {"op": "accept"}),
        ("specivo_link_suggestion", {"op": "dismiss"}),
    )
    before = await fingerprint(db_session)
    problems = []
    for reader in (r for r in OUTSIDE if r.who in FEW):
        for name, args in calls:
            for mine, other in (("ref", "other_ref"), ("other_ref", "ref")):
                said = [
                    await answer(chats, db_session, reader, tool(name), {**args, mine: chats.ids["issue"], other: ref})
                    for ref in (chats.item_ref, _nowhere(chats))
                ]
                (hidden, refused), (missing, _) = said
                where = f"{name} {args['op']} with the chat as {other} as {reader.name}: {hidden[:160]!r}"
                if not refused or not _same(hidden, missing, chats):
                    problems.append(f"{where} vs {missing[:160]!r}")
                if told := _told(chats, hidden):
                    problems.append(f"{where}: LEAK of {told}")
    assert not problems, report(problems)
    assert before == await fingerprint(db_session)


async def _person(client: AsyncClient, cw: ChatLeakWorld, who: str, method: str, number: int) -> Response:
    url = f"/api/v1/projects/{cw.key}/external-participants/{number}/"
    body = {"json": {"organisation": "ACME"}} if method == "PATCH" else {}
    return await call(client, cw.world, who, method, url, **body)


async def test_a_person_named_only_in_a_hidden_chat_cannot_be_changed(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    person = chats.ids["participant"]
    before = await fingerprint(db_session)
    problems = []
    for who in FEW:
        for method in ("PATCH", "DELETE"):
            hidden = await _person(client, chats, who, method, person)
            missing = await _person(client, chats, who, method, MISSING_NUMBER)
            if (hidden.status_code, hidden.text) != (missing.status_code, missing.text) or hidden.status_code < 400:
                problems.append(f"{method} as {who}: {hidden.status_code} {hidden.text!r} vs {missing.text!r}")
    assert not problems, report(problems)
    assert before == await fingerprint(db_session)
    assert (await _person(client, chats, "author", "PATCH", person)).status_code == 200


async def test_marking_a_notification_tells_nothing_of_its_chat(client: AsyncClient, chats: ChatLeakWorld) -> None:
    url = "/api/v1/notifications/{}/"
    problems, inside = [], []
    for reader in keyed(READERS):
        number = chats.notifications.get(str(reader.who))
        if number is None or not reader.controls:
            continue
        done = await call(client, chats.world, reader.who, "PATCH", url.format(number), json={"read": True})
        all_done = await call(client, chats.world, reader.who, "POST", "/api/v1/notifications/bulk/", json=_ALL)
        told = _told(chats, done.text + all_done.text)
        if reader.may_open:
            inside.append(MARKERS["title"] in done.text)
        elif told:
            problems.append(f"{reader.name}: {done.status_code}: LEAK of {told}")
    assert not problems, report(problems)
    assert inside and all(inside), "nobody inside was shown the title: the check proves nothing"


_ALL = {"action": "read", "filter": {}}


async def test_a_used_connect_code_tells_only_who_may_open_the_chat(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """The dialog of whoever made a code shows the chat it was used for; its maker may have lost the chat since."""
    code_id = await db_session.scalar(select(ConnectCode.id).where(ConnectCode.conversation_id == chats.chat_ids[0]))
    assert code_id is not None
    told = {}
    for maker in ("author", "manager"):
        made_by = update(ConnectCode).where(ConnectCode.id == code_id).values(created_by_id=chats.users[maker].id)
        await db_session.execute(made_by)
        await db_session.commit()
        headers = await browser_headers(client, chats.users[maker].login)
        resp = await client.get(f"/projects/{chats.key}/conversations/connect/{code_id}/", headers=headers)
        assert resp.status_code == 200, resp.text
        told[maker] = _told(chats, resp.text)
    assert MARKERS["title"] in told["author"]
    assert told["manager"] == []


async def test_a_link_of_a_chat_is_not_reached_through_a_meeting(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """Chats and meetings keep the links of their passages in one table; a meeting's route knows its own only."""
    number = await meeting_with(client, chats.world, ("Alex Rivera", "Good morning."), who="manager")
    links = f"{chats.world.base}{number}/passage-links"
    before = await fingerprint(db_session)
    for method, tail in (("DELETE", ""), ("POST", "confirm/"), ("POST", "reject/")):
        hidden, missing = [
            await call(client, chats.world, "manager", method, f"{links}/{link}/{tail}")
            for link in (chats.ids["link"], MISSING_NUMBER)
        ]
        assert hidden.status_code == 404, f"{method} {tail}: {hidden.text}"
        assert hidden.text == missing.text
    assert before == await fingerprint(db_session)
