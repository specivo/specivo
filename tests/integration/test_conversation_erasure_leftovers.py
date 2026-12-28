"""What an erasure could overlook: old history, words that look erased, chat names, action items, jobs that die."""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.models.meeting import ExternalParticipant
from specivo.services import conversation_erasure, erased_copies
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.conversation_search_world import meeting_row, meeting_with
from tests.integration.erasure_world import (
    account,
    admin_headers,
    confirm,
    erase,
    legacy_transcript_replacement,
    preview,
    report,
    tables_holding,
)
from tests.integration.ingest_world import chat_url, conversation_of, message, sent
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import build_request_world, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

MARK = "zanzibar"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_request_world(db_session, "ERL")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


async def _guest(db: AsyncSession, world: World) -> ExternalParticipant:
    guest = ExternalParticipant(project_id=world.project.id, name="Dana", email="dana@client.example")
    db.add(guest)
    await db.commit()
    return guest


async def _map(client: AsyncClient, world: World, number: int, label: str, guest: ExternalParticipant) -> Response:
    url = f"{world.base}{number}/speakers/"
    listed = (await call(client, world, "author", "GET", url)).json()["items"]
    speaker = next(s for s in listed if s["label"] == label)
    body = {"external_participant_id": guest.id}
    return await call(client, world, "author", "PATCH", f"{url}{speaker['id']}/", json=body)


async def _edit(client: AsyncClient, db: AsyncSession, world: World, number: int, passage: int, text: str) -> None:
    chat = await meeting_row(db, world, number)
    version = await db.scalar(
        select(Passage.lock_version).where(Passage.conversation_id == chat.id, Passage.number == passage)
    )
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/passages/{passage}/",
        json={"lock_version": version, "text": text},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("label", ["Dana", "Dana Reed"])
async def test_the_history_of_a_replaced_transcript_loses_its_words(
    client: AsyncClient, world: World, db_session: AsyncSession, label: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = f"Dana {MARK}" if label != "Dana" else label
    number = await meeting_with(client, world, (old, f"The {MARK} price"), ("Sam Lee", "Fine"), (old, f"{MARK} two"))
    await _edit(client, db_session, world, number, 1, f"The {MARK} price is high")
    gone = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/3/")
    assert gone.status_code in (200, 204), gone.text
    body = f"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n<v {label}>New words</v>\n"
    files = {"file": ("better.vtt", body.encode(), "text/vtt")}
    url = f"{world.base}{number}/transcript/?mode=replace"
    with legacy_transcript_replacement(monkeypatch):
        again = await call(client, world, "author", "POST", url, files=files)
    assert again.status_code == 201, again.text
    guest = await _guest(db_session, world)
    assert (await _map(client, world, number, label, guest)).status_code == 200
    shown = await preview(client, world, external_participant_ids=[guest.id])
    done = await erase(client, db_session, world, external_participant_ids=[guest.id])
    assert await tables_holding(db_session, MARK) == []
    assert shown["conversations"][0]["replaced_history"] >= 1
    assert done["conversations"][0]["counts"]["replaced_history"] >= 1


async def test_a_redaction_undone_after_the_replacement_leaves_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await meeting_with(client, world, ("Dana", f"The {MARK} price"), ("Sam Lee", "Fine"))
    author = await browser_headers(client, world.user("author").login)
    hidden = await client.post(f"{world.base}{number}/passages/1/redact/", json={}, headers=author)
    assert hidden.status_code == 200, hidden.text
    admin = await admin_headers(client, world)
    files = {"file": ("new.vtt", b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n<v Dana>New words</v>\n", "text/vtt")}
    data = {"mode": "replace", "force_redactions": "true"}
    with legacy_transcript_replacement(monkeypatch):
        again = await client.post(f"{world.base}{number}/transcript/", data=data, files=files, headers=admin)
    assert again.status_code == 201, again.text
    url = f"{world.base}{number}/redactions/"
    [item] = (await client.get(url, headers=admin)).json()["items"]
    body = {"confirm": True, "unplaced": "shown"}
    undone = await client.post(f"{url}{item['id']}/undo/", json=body, headers=admin)
    assert undone.status_code == 200, undone.text
    assert "conv.passage_revisions" in await tables_holding(db_session, MARK)
    guest = await _guest(db_session, world)
    assert (await _map(client, world, number, "Dana", guest)).status_code == 200
    await erase(client, db_session, world, external_participant_ids=[guest.id])
    assert await tables_holding(db_session, MARK) == []


async def test_a_chat_title_with_the_name_in_it_is_to_be_checked(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    sender = {"external_user_id": "777", "display_name": "Dana Reed"}
    await sent(client, world, source, message("m1", "Hello", minute=1, sender=sender))
    chat = await conversation_of(db_session, source)
    assert chat is not None
    values = {"title": "VIP Dana Reed", "source_facts": {"title": "Dana Reed", "type": "im"}}
    await db_session.execute(update(Conversation).where(Conversation.id == chat.id).values(**values))
    await db_session.commit()
    done = await erase(client, db_session, world, accounts=[account(source, "777")])
    assert done["conversations"][0]["counts"]["title_check"] == 1


async def test_a_passage_that_says_erased_itself_is_erased(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Dana", f"The {MARK} price"))
    await _edit(client, db_session, world, number, 1, "[erased]")
    guest = await _guest(db_session, world)
    assert (await _map(client, world, number, "Dana", guest)).status_code == 200
    await erase(client, db_session, world, external_participant_ids=[guest.id])
    assert await tables_holding(db_session, MARK) == []


@pytest.mark.parametrize("own_id", [True, False])
async def test_the_name_of_a_direct_chat_goes_and_does_not_come_back(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, own_id: bool
) -> None:
    sender = {"external_user_id": "777", "display_name": "Dana Reed"}
    await sent(client, world, source, message("m1", "Hello", minute=1, sender=sender))
    chat = await conversation_of(db_session, source)
    assert chat is not None
    # Named by the account's id; or by an id of its own.
    title = f"Dana {MARK}" if not own_id else "Dana Reed"
    values: dict[str, object] = {"title": title, "source_facts": {"title": title, "type": "im"}}
    if not own_id:
        values["external_chat_id"] = "777"
    await db_session.execute(update(Conversation).where(Conversation.id == chat.id).values(**values))
    await db_session.commit()
    await erase(client, db_session, world, accounts=[account(source, "777")])
    if own_id:
        again = await call(client, world, "bot", "PUT", chat_url(source), json={"title": "Dana Reed", "type": "im"})
        assert again.status_code == 200, again.text
    row = await db_session.get(Conversation, chat.id, populate_existing=True)
    assert row is not None and row.title == row.source_facts["title"] == "Erased person"


async def test_a_meeting_whose_action_items_may_repeat_the_words_is_to_be_checked(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Dana", "call me on 5550199"))
    item = await call(
        client,
        world,
        "manager",
        "POST",
        f"{world.base}{number}/action-items/",
        json={"text": "Client: call me on 5550199 asap"},
    )
    assert item.status_code == 201, item.text
    guest = await _guest(db_session, world)
    assert (await _map(client, world, number, "Dana", guest)).status_code == 200
    done = await erase(client, db_session, world, external_participant_ids=[guest.id])
    assert [(c["kind"], c["outcome"]) for c in done["conversations"][0]["copies"]] == [("meeting", "check")]


async def test_a_step_that_kills_the_worker_does_not_stop_the_others(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, chats = [], []
    for _i in range(2):
        number = await meeting_with(client, world, ("Dana", f"The {MARK} price"))
        guest = await _guest(db_session, world)
        assert (await _map(client, world, number, "Dana", guest)).status_code == 200
        body = await preview(client, world, external_participant_ids=[guest.id])
        assert (await confirm(client, world, body["id"])).status_code == 202
        ids.append(body["id"])
        chats.append((await meeting_row(db_session, world, number)).id)
    replace = erased_copies.replace

    async def dies(session: AsyncSession, conversation: Conversation, *args: object) -> dict:
        if conversation.id == chats[0]:
            raise asyncio.CancelledError
        return await replace(session, conversation, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(erased_copies, "replace", dies)
    for _try in range(conversation_erasure.MAX_ATTEMPTS):
        with pytest.raises(asyncio.CancelledError):
            await conversation_erasure.run(db_session)
        await db_session.rollback()
    assert (await report(client, world, ids[1]))["status"] == "done"
    await conversation_erasure.run(db_session)
    failed = await report(client, world, ids[0])
    assert (failed["status"], failed["error"]) == ("failed", "interrupted")


async def test_nobody_is_mapped_while_the_erasure_runs(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Dana", f"The {MARK} price"), ("Sam Lee", "Fine"))
    guest, other = await _guest(db_session, world), await _guest(db_session, world)
    assert (await _map(client, world, number, "Dana", guest)).status_code == 200
    body = await preview(client, world, external_participant_ids=[guest.id])
    assert (await confirm(client, world, body["id"])).status_code == 202
    url = f"{world.base}{number}/passages/1/"
    moved = await call(client, world, "author", "PATCH", url, json={"lock_version": 1, "speaker": "Somebody else"})
    split = await call(client, world, "author", "POST", f"{url}split/", json={"at": 4})
    merged = await call(client, world, "author", "POST", f"{url}merge/", json={"force": True})
    for refused in (moved, split, merged, await _map(client, world, number, "Dana", other)):
        assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "erasure_running")
    await conversation_erasure.run(db_session)
    assert await tables_holding(db_session, MARK) == []


async def test_passages_given_to_another_speaker_before_are_listed(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    cues = (("Dana", f"The {MARK} price is high"), ("Sam Lee", "Fine"), ("Dana", f"{MARK} two"), ("Dana", "Back again"))
    number = await meeting_with(client, world, *cues)
    guest = await _guest(db_session, world)
    assert (await _map(client, world, number, "Dana", guest)).status_code == 200
    passages = f"{world.base}{number}/passages/"
    for passage, speaker, version in ((1, "Sam Lee", 1), (3, "Sam Lee", 1), (4, "Sam Lee", 1), (4, "Dana", 2)):
        body = {"lock_version": version, "speaker": speaker}
        resp = await call(client, world, "author", "PATCH", f"{passages}{passage}/", json=body)
        assert resp.status_code == 200, resp.text
    split = await call(client, world, "author", "POST", f"{passages}1/split/", json={"at": 12})
    assert split.status_code == 200, split.text
    gone = await call(client, world, "author", "DELETE", f"{passages}3/")
    assert gone.status_code in (200, 204), gone.text
    shown = await preview(client, world, external_participant_ids=[guest.id])
    # Both halves of 1, and 3, whose text the history still has; 4 is theirs again.
    assert shown["conversations"][0]["given_away"] == 3
    done = await erase(client, db_session, world, external_participant_ids=[guest.id])
    [part] = done["conversations"]
    assert (part["given_away"], part["merged_into"]) == ([1, 3, 5], [])
    chat = await meeting_row(db_session, world, number)
    texts = await db_session.scalars(
        select(Passage.text).where(Passage.conversation_id == chat.id).order_by(Passage.position)
    )
    assert texts.all() == [f"The {MARK}", "price is high", "Fine", "[erased]"]


async def test_a_merged_passage_that_was_split_again_is_listed_with_both_parts(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Sam Lee", "We begin"), ("Dana", f"The {MARK} price is high"))
    guest = await _guest(db_session, world)
    assert (await _map(client, world, number, "Dana", guest)).status_code == 200
    passages = f"{world.base}{number}/passages/"
    merged = await call(client, world, "author", "POST", f"{passages}1/merge/", json={"force": True})
    assert merged.status_code == 200, merged.text
    split = await call(client, world, "author", "POST", f"{passages}1/split/", json={"at": 8})
    assert split.status_code == 200, split.text
    done = await erase(client, db_session, world, external_participant_ids=[guest.id])
    assert done["conversations"][0]["merged_into"] == [1, 3]
