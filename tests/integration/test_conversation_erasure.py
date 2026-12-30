"""Erasing a person: nothing of theirs is left anywhere, everything of the others is, and who may do it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.erasure import ErasureBlock, ErasureRequest
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.message import PassageReaction
from specivo.conversations.models.passage import Passage
from specivo.models.issue import Issue
from specivo.models.meeting import ExternalParticipant
from specivo.models.search import EmbeddingModel
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.webhook import Webhook, WebhookDelivery
from specivo.services import conversation_erasure, erased_copies
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers, replayed_headers
from tests.integration.chat_people_world import link, map_to
from tests.integration.conversation_search_world import chunks, embed_all, found, meeting_row, meeting_with, redact
from tests.integration.erasure_world import (
    ERASURES,
    account,
    admin_headers,
    ask,
    confirm,
    erase,
    preview,
    report,
    tables_holding,
)
from tests.integration.ingest_world import SOURCES, chat_url, conversation_of, message, sent, stored
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import act, build_request_world, one_request, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: Part of everything the erased person says, is called, or owns.
MARK = "zanzibar"
CLIENT = "501"
SAM = {"external_user_id": "777", "display_name": "Sam Lee"}


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "ERA")
    world.project.is_public = False
    await db_session.commit()
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


def _dana(external_id: str, words: str, minute: int, **fields: object) -> dict:
    sender = {"external_user_id": CLIENT, "display_name": f"Dana {MARK}", "username": f"dana_{MARK}"}
    return message(external_id, words, minute=minute, sender=sender, **fields)


async def _chat(db: AsyncSession, source: dict) -> Conversation:
    row = await conversation_of(db, source)
    assert row is not None
    return row


async def _audit(db: AsyncSession, event: str) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# Chats
# ---------------------------------------------------------------------------


async def test_nothing_of_the_person_is_left_in_any_table(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    first = f"The {MARK} gate has been shut since Monday"
    request = await one_request(client, world, source, first)
    made = await act(
        client, world, "author", request, "issue", subject=first, tracker_id=world.tracker_id, copy_quote=True
    )
    assert made.status_code == 201, made.text
    issue_id = made.json()["issue_id"]
    file = {"kind": "document", "filename": f"{MARK}.txt", "text": f"notes about {MARK} here"}
    await sent(
        client,
        world,
        source,
        _dana("e1", f"Second {MARK} words", 5, attachments=[file]),
        _dana("e2", f"A secret {MARK} code", 6),
        message("s1", "We will look at the gate", minute=7, sender=SAM, reply_to_external_id="e1"),
    )
    await sent(
        client,
        world,
        source,
        _dana("e1", f"Second {MARK} words, corrected", 5, version=2, attachments=[file]),
        {
            "type": "reaction",
            "external_id": "s1",
            "occurred_at": message("x", minute=8)["occurred_at"],
            "sender": {"external_user_id": CLIENT, "display_name": f"Dana {MARK}"},
            "emoji": "👍",
            "action": "add",
        },
    )
    chat = await _chat(db_session, source)
    before = await stored(db_session, source)
    others = {p.number: p.text for p in before if MARK not in p.text}
    secret = next(p for p in before if p.external_id == "e2")
    await redact(
        client,
        world,
        f"/api/v1/projects/{world.project.key}/conversations/chat/{chat.number}/passages/{secret.number}/redact/",
        secret,
        MARK,
    )
    model = EmbeddingModel(name="erasure-test", provider="mock", model_name="erasure-test", dimensions=384)
    db_session.add(model)
    await db_session.flush()
    old = await chunks(db_session, chat)
    await embed_all(db_session, old, model.id)
    hook = Webhook(project_id=world.project.id, url="https://hooks.example/in", secret="s", events=["issue.created"])
    db_session.add(hook)
    await db_session.flush()
    issue = await db_session.get(Issue, issue_id)
    assert issue is not None and MARK in (issue.description or "") and MARK in issue.subject
    body = {"event": "issue.created", "data": {"issue": {"id": issue_id, "description": issue.description}}}
    db_session.add(WebhookDelivery(webhook_id=hook.id, event="issue.created", payload=body, response_body=MARK))
    await db_session.commit()
    assert {"conv.passages", "conv.passage_revisions", "conv.passage_redactions", "conv.passage_attachments"} <= set(
        await tables_holding(db_session, MARK)
    )

    done = await erase(client, db_session, world, accounts=[account(source, CLIENT)])

    assert await tables_holding(db_session, MARK) == []
    assert (done["status"], done["error"]) == ("done", None)
    [row] = done["conversations"]
    assert (row["kind"], row["number"], row["finished"]) == ("chat", chat.number, True)
    assert row["copies"] == [{"kind": "issue", "id": issue_id, "ref": made.json()["issue_ref"], "outcome": "replaced"}]
    assert row["counts"]["passages"] == done["counts"]["passages"] == 3 and row["counts"]["reactions"] == 1
    after = await stored(db_session, source)
    assert {p.number: p.text for p in after if p.number in others} == others
    assert {p.text for p in after if p.number not in others} == {"[erased]"}
    answer = next(p for p in after if p.external_id == "s1")
    assert answer.reply_to_number == next(p.number for p in after if p.external_id == "e1")
    left = await chunks(db_session, chat)
    assert not {c.id for c in left} & {c.id for c in old if MARK in c.content}
    assert not any("[erased]" in c.content for c in left)
    assert await db_session.scalar(select(func.count()).select_from(PassageReaction)) == 0
    assert await db_session.scalar(select(func.count()).select_from(ErasureBlock)) == 0
    [asked] = await _audit(db_session, "conversation_erasure_requested")
    [ended] = await _audit(db_session, "conversation_erasure_completed")
    assert asked.user_id == world.user("admin").id and ended.details["autonomous"] is True
    assert ended.details["counts"]["passages"] == 3


async def test_every_reader_sees_the_placeholder(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    chat = await _chat(db_session, source)
    await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    base = f"/api/v1/projects/{world.project.key}/conversations/chat/{chat.number}/"
    for who in ("author", "admin"):
        for headers in (
            {"Authorization": f"Bearer {world.keys[who]}"},
            await admin_headers(client, world, who),
        ):
            resp = await client.get(f"{base}passages/", headers=headers)
            assert resp.status_code == 200 and MARK not in resp.text and "[erased]" in resp.text
            people = await client.get(f"{base}people/", headers=headers)
            assert "Erased person" in people.text and MARK not in people.text
        assert (await found(client, world, who, MARK))["total_count"] == 0
    assert (await call(client, world, "outsider", "GET", f"{base}passages/")).status_code in (403, 404)


async def test_messages_after_the_erasure(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    await erase(client, db_session, world, accounts=[account(source, CLIENT)], block=True)
    rows = await sent(
        client,
        world,
        source,
        _dana("m2", f"More {MARK}", 2),
        _dana("m1", f"My {MARK} words again", 1, version=2),
        message("o1", "Hello", minute=3, sender=SAM),
    )
    assert [(r["result"], r["reason"]) for r in rows] == [
        ("dropped", "erased_person"),
        ("dropped", "erased_person"),
        ("stored", None),
    ]
    assert await tables_holding(db_session, MARK) == []
    [block] = (await db_session.scalars(select(ErasureBlock))).all()
    assert (block.kept, len(block.key_hash)) == (True, 64)
    # Neither the bot's preference nor a link makes a row with the account's id.
    url = f"{SOURCES}{source['id']}/identities/{CLIENT}/preferences/"
    told = await call(client, world, "bot", "POST", url, json={"do_not_record": False})
    assert (told.status_code, told.json()["do_not_record"]) == (200, True)
    admin = await admin_headers(client, world)
    linked = await client.put(
        f"{SOURCES}{source['id']}/links/{CLIENT}/", json={"user_id": world.user("member").id}, headers=admin
    )
    assert (linked.status_code, linked.json()["errors"][0]["code"]) == (409, "account_erased")
    assert await db_session.scalar(select(ChatIdentity.id).where(ChatIdentity.external_user_id == CLIENT)) is None
    # An administrator records them again.
    lifted = await client.put(url, json={"do_not_record": False}, headers=admin)
    assert (lifted.status_code, lifted.json()["do_not_record"]) == (200, False)
    [row] = await sent(client, world, source, _dana("m3", "Back again", 9))
    assert row["result"] == "stored"


async def test_without_a_block_an_old_message_does_not_come_back(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    [again, new] = await sent(
        client, world, source, _dana("m1", f"My {MARK} words", 1, version=2), message("m2", "A new one", minute=2)
    )
    assert (again["result"], again["reason"], new["result"]) == ("dropped", "deleted", "stored")
    texts = [p.text for p in await stored(db_session, source)]
    assert not any(MARK in text for text in texts)


async def test_a_direct_chat_loses_its_name_and_id(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    chat = await _chat(db_session, source)
    chat_id = chat.id
    await db_session.execute(
        update(Conversation)
        .where(Conversation.id == chat_id)
        .values(
            external_chat_id=CLIENT, title=f"Dana {MARK}", source_facts={"title": f"Dana {MARK}", "type": "private"}
        )
    )
    await db_session.commit()
    await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    row = await db_session.get(Conversation, chat_id, populate_existing=True)
    assert row is not None
    assert (row.external_chat_id, row.title, row.status) == (None, "Erased person", "archived")
    assert row.source_facts == {"title": "Erased person", "title_erased": True, "type": "private"}


# ---------------------------------------------------------------------------
# Meetings
# ---------------------------------------------------------------------------


async def _guest(db: AsyncSession, world: World, name: str) -> ExternalParticipant:
    guest = ExternalParticipant(
        project_id=world.project.id, name=name, email=f"{MARK}@client.example", organisation=f"{MARK} Ltd"
    )
    db.add(guest)
    await db.commit()
    return guest


async def _map_speaker(client: AsyncClient, world: World, number: int, label: str, guest_id: int) -> None:
    url = f"{world.base}{number}/speakers/"
    speakers = (await call(client, world, "author", "GET", url)).json()
    speakers = speakers["items"] if isinstance(speakers, dict) else speakers
    speaker = next(s for s in speakers if s["label"] == label)
    resp = await call(
        client, world, "author", "PATCH", f"{url}{speaker['id']}/", json={"external_participant_id": guest_id}
    )
    assert resp.status_code == 200, resp.text


async def test_a_meeting_split_merged_and_redacted(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    name = f"Dana {MARK}"
    number = await meeting_with(
        client,
        world,
        (name, f"The {MARK} price is too high for us"),
        ("Sam Lee", "We can talk about the price"),
        (name, f"Then the {MARK} order stands"),
        ("Sam Lee", "Good, thank you"),
        (name, f"One more {MARK} thing to say"),
    )
    guest = await _guest(db_session, world, name)
    await _map_speaker(client, world, number, name, guest.id)
    chat = await meeting_row(db_session, world, number)
    passages = f"{world.base}{number}/passages/"

    async def row(n: int) -> Passage:
        found = await db_session.scalar(
            select(Passage)
            .where(Passage.conversation_id == chat.id, Passage.number == n)
            .execution_options(populate_existing=True)
        )
        assert found is not None
        return found

    body = {"at": 12, "lock_version": (await row(1)).lock_version}
    split = await call(client, world, "author", "POST", f"{passages}1/split/", json=body)
    assert split.status_code == 200, split.text
    merged = await call(
        client,
        world,
        "author",
        "POST",
        f"{passages}2/merge/",
        json={"lock_version": (await row(2)).lock_version, "force": True},
    )
    assert merged.status_code == 200, merged.text
    await redact(client, world, f"{passages}5/redact/", await row(5), MARK)
    item = await call(
        client,
        world,
        "manager",
        "POST",
        f"{world.base}{number}/action-items/",
        json={"text": f"One more {MARK} thing to say"},
    )
    assert item.status_code == 201, item.text

    done = await erase(client, db_session, world, external_participant_ids=[guest.id])

    [part] = done["conversations"]
    assert done["status"] == "done" and part["merged_into"] == [2]
    assert (await row(1)).text == "[erased]" and (await row(5)).text == "[erased]"
    assert (await row(4)).text == "Good, thank you"
    # Only the passage of somebody else that the words were merged into still has them, as the report says.
    left = await tables_holding(db_session, MARK)
    assert left == ["conv.passage_chunks", "conv.passages"]
    assert await db_session.get(ExternalParticipant, guest.id, populate_existing=True) is None
    files = {"file": ("again.vtt", b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n<v Sam Lee>Hi</v>\n", "text/vtt")}
    again = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/?mode=append", files=files)
    assert again.status_code == 403, again.text


async def test_a_participant_who_is_still_listed_keeps_a_nameless_row(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Guest", f"My {MARK} words"))
    chat = await meeting_row(db_session, world, number)
    guest = await _guest(db_session, world, f"Dana {MARK}")
    from specivo.models.meeting import Meeting, MeetingParticipant

    meeting = await db_session.scalar(select(Meeting).where(Meeting.conversation_id == chat.id))
    assert meeting is not None
    db_session.add(MeetingParticipant(meeting_id=meeting.id, external_participant_id=guest.id))
    await db_session.commit()
    await _map_speaker(client, world, number, "Guest", guest.id)
    done = await erase(client, db_session, world, external_participant_ids=[guest.id])
    await db_session.refresh(guest)
    assert (guest.name, guest.email, guest.organisation) == ("Erased person", None, None)
    assert done["counts"]["external_participants"] == 1
    assert await tables_holding(db_session, MARK) == []


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


async def test_the_preview_shows_what_was_not_picked(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", "One", 1), message("m2", "Two", minute=2, sender=SAM))
    guest = await _guest(db_session, world, f"Dana {MARK}")
    mapped = await map_to(client, db_session, world, source, CLIENT, external_participant_id=guest.id)
    assert mapped.status_code == 200, mapped.text
    body = await preview(client, world, accounts=[account(source, CLIENT)])
    assert [p["id"] for p in body["connected_participants"]] == [guest.id]
    # As somebody not picked, the speaker stays out of the request.
    assert (body["kept_speakers"], body["conversation_count"]) == (1, 0)
    body = await preview(client, world, external_participant_ids=[guest.id])
    assert [a["external_user_id"] for a in body["connected_accounts"]] == [CLIENT]
    assert (body["passage_count"], body["connected_participants"], body["kept_speakers"]) == (1, [], 0)
    kept = await db_session.scalars(select(ErasureRequest.subject))
    assert not any(MARK in str(subject) for subject in kept)


async def test_a_legal_hold_refuses_everything(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    chat = await _chat(db_session, source)
    hold = f"/api/v1/projects/{world.project.key}/conversations/chat/{chat.number}/legal-hold/"
    assert (await call(client, world, "admin", "PUT", hold)).status_code == 200
    body = await preview(client, world, accounts=[account(source, CLIENT)])
    assert body["conversations"][0]["legal_hold"] is True
    refused = await confirm(client, world, body["id"])
    error = refused.json()["errors"][0]
    assert (refused.status_code, error["code"]) == (409, "conversation_on_hold")
    held = [{"project_key": world.project.key, "kind": "chat", "number": chat.number}]
    assert error["details"] == {"held": held, "total": 1}
    assert (await report(client, world, body["id"]))["status"] == "preview"
    assert await db_session.scalar(select(func.count()).select_from(ErasureBlock)) == 0
    assert (await call(client, world, "admin", "DELETE", hold)).status_code == 200
    assert (await confirm(client, world, body["id"])).status_code == 202
    late = await call(client, world, "admin", "PUT", hold)
    assert (late.status_code, late.json()["errors"][0]["code"]) == (409, "erasure_running")
    [row] = await sent(client, world, source, _dana("m2", f"More {MARK}", 2))
    assert row["reason"] == "erased_person"
    await conversation_erasure.run(db_session)
    assert (await call(client, world, "admin", "PUT", hold)).status_code == 200


async def test_what_a_confirmation_needs(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", "One", 1))
    body = await preview(client, world, accounts=[account(source, CLIENT)])
    for phrase in ("", "erase", "ERASE 0", body["confirm_phrase"].lower()):
        wrong = await confirm(client, world, body["id"], phrase)
        assert (wrong.status_code, wrong.json()["errors"][0]["code"]) == (422, "wrong_phrase")
    await db_session.execute(
        update(ErasureRequest)
        .where(ErasureRequest.id == body["id"])
        .values(created_at=datetime.now(UTC) - timedelta(hours=25))
    )
    await db_session.commit()
    late = await confirm(client, world, body["id"])
    assert (late.status_code, late.json()["errors"][0]["code"]) == (409, "preview_expired")
    assert (await confirm(client, world, 999_999_999)).status_code == 404
    fresh = await preview(client, world, accounts=[account(source, CLIENT)])
    assert (await confirm(client, world, fresh["id"])).status_code == 202
    twice = await confirm(client, world, fresh["id"])
    assert (twice.status_code, twice.json()["errors"][0]["code"]) == (409, "erasure_started")
    for bad in ({}, {"accounts": []}, {"accounts": [account(source, CLIENT)], "names": ["x"]}):
        assert (await ask(client, world, **bad)).status_code == 422
    assert (await ask(client, world, accounts=[account(source, "nobody")])).status_code == 404
    assert (await ask(client, world, external_participant_ids=[999_999_999])).status_code == 404


async def test_a_preview_is_audited_with_ids_only(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    body = await preview(client, world, accounts=[account(source, CLIENT)], block=True)
    [row] = await _audit(db_session, "conversation_erasure_previewed")
    assert (row.user_id, row.resource_id) == (world.user("admin").id, body["id"])
    assert row.details == {
        "accounts": 1,
        "external_participant_ids": [],
        "block": True,
        "status": "preview",
        "counts": {},
    }
    assert (await ask(client, world, accounts=[account(source, "nobody")])).status_code == 404
    assert len(await _audit(db_session, "conversation_erasure_previewed")) == 1


async def test_a_linked_account_is_a_user(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", "One", 1))
    await link(client, world, source, CLIENT, "member")
    refused = await ask(client, world, accounts=[account(source, CLIENT)])
    assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "account_linked_to_user")


async def test_only_an_administrator_at_a_browser(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", "One", 1))
    body = await preview(client, world, accounts=[account(source, CLIENT)])
    phrase = {"phrase": body["confirm_phrase"], "fingerprint": body["fingerprint"]}
    picked = {"accounts": [account(source, CLIENT)]}
    routes = (
        ("POST", ERASURES, picked),
        ("POST", f"{ERASURES}{body['id']}/confirm/", phrase),
        ("GET", f"{ERASURES}{body['id']}/", None),
    )
    for method, url, sent_body in routes:
        by_key = await call(client, world, "admin", method, url, json=sent_body)
        assert (by_key.status_code, by_key.json()["errors"][0]["code"]) == (403, "api_key_not_allowed")
        token = await replayed_headers(client, world.user("admin").login)
        assert (await client.request(method, url, json=sent_body, headers=token)).status_code == 403
        for who in ("author", "bot", "bot_for_author", "manager"):
            assert (await call(client, world, who, method, url, json=sent_body)).status_code == 403
        author = await browser_headers(client, world.user("author").login)
        assert (await client.request(method, url, json=sent_body, headers=author)).status_code == 403
    assert (await report(client, world, body["id"]))["status"] == "preview"


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


async def test_a_run_that_was_stopped_goes_on(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("specivo.conversations.services.erasure.BATCH", 2)
    await sent(client, world, source, *(_dana(f"m{i}", f"{MARK} number {i}", i) for i in range(1, 6)))
    body = await preview(client, world, accounts=[account(source, CLIENT)])
    assert (await confirm(client, world, body["id"])).status_code == 202
    left = [2]

    def stop_after_one() -> bool:
        left[0] -= 1
        return left[0] < 1

    assert await conversation_erasure.run(db_session, stop_after_one) == 0
    part = await report(client, world, body["id"])
    assert (part["status"], part["conversations"][0]["counts"]["passages"]) == ("running", 2)
    replace, calls = erased_copies.replace, [0]

    async def fails_once(*args: object, **kwargs: object) -> dict:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError(f"about {MARK}")
        return await replace(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(erased_copies, "replace", fails_once)
    assert await conversation_erasure.run(db_session) == 0
    assert (await report(client, world, body["id"]))["error"] == "RuntimeError"
    assert await conversation_erasure.run(db_session) == 1
    done = await report(client, world, body["id"])
    assert (done["status"], done["error"], done["counts"]["passages"]) == ("done", None, 5)
    assert await tables_holding(db_session, MARK) == []


async def test_a_job_that_keeps_failing_gives_up_and_can_be_confirmed_again(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    body = await preview(client, world, accounts=[account(source, CLIENT)])
    assert (await confirm(client, world, body["id"])).status_code == 202

    async def fails(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError(MARK)

    with monkeypatch.context() as patched:
        patched.setattr(erased_copies, "replace", fails)
        for _try in range(conversation_erasure.MAX_ATTEMPTS):
            await conversation_erasure.run(db_session)
    failed = await report(client, world, body["id"])
    assert (failed["status"], failed["error"]) == ("failed", "RuntimeError")
    [row] = await sent(client, world, source, _dana("m2", "Still not stored", 2))
    assert row["reason"] == "erased_person"
    assert (await confirm(client, world, body["id"])).status_code == 202
    await conversation_erasure.run(db_session)
    assert (await report(client, world, body["id"]))["status"] == "done"
    assert await tables_holding(db_session, MARK) == []


# ---------------------------------------------------------------------------
# Who is not recorded
# ---------------------------------------------------------------------------


async def test_do_not_record(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    await sent(client, world, source, _dana("m1", "Before", 1))
    url = f"{SOURCES}{source['id']}/identities/{CLIENT}/preferences/"
    told = await call(client, world, "bot", "POST", url, json={"do_not_record": True})
    assert (told.status_code, told.json()) == (200, {"external_user_id": CLIENT, "do_not_record": True})
    gone = {"type": "delete", "external_id": "m1"}
    rows = await sent(client, world, source, _dana("m2", "After", 2), _dana("m1", "Changed", 1, version=2))
    assert {(r["result"], r["reason"]) for r in rows} == {("dropped", "do_not_record")}
    assert [p.text for p in await stored(db_session, source) if p.external_id == "m1"] == ["Before"]
    [deleted] = await sent(client, world, source, gone)
    assert deleted["result"] == "updated"
    admin = await admin_headers(client, world)
    again = await client.put(url, json={"do_not_record": False}, headers=admin)
    assert again.json()["do_not_record"] is False
    [row] = await sent(client, world, source, _dana("m3", "Later", 3))
    assert row["result"] == "stored"
    events = await _audit(db_session, "chat_account_do_not_record_changed")
    assert [(e.details["do_not_record"], e.details["by"]) for e in events] == [
        (True, "user"),
        (False, "administrator"),
    ]
    assert not any(CLIENT == str(value) for e in events for value in e.details.values())
    for who, method in (("stranger_bot", "POST"), ("author", "POST"), ("author", "PUT"), ("admin", "PUT")):
        resp = await call(client, world, who, method, url, json={"do_not_record": True})
        assert resp.status_code in (403, 404), (who, method)
    assert (await call(client, world, "bot", "POST", url, json={"do_not_record": "yes"})).status_code == 422


async def test_the_wish_outlives_the_data(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, _dana("m1", f"My {MARK} words", 1))
    url = f"{SOURCES}{source['id']}/identities/{CLIENT}/preferences/"
    await call(client, world, "bot", "POST", url, json={"do_not_record": True})
    done = await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    assert done["counts"]["blocked_accounts"] == 1
    [row] = await sent(client, world, source, _dana("m2", f"More {MARK}", 2))
    assert row["reason"] == "erased_person"
    assert await tables_holding(db_session, MARK) == []
    assert chat_url(source)  # the chat itself goes on
