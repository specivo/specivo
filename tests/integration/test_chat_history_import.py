"""Older history from an export file: it is stored as the bot's messages are, once, and nothing that must stay out is.

Every count here is of stored passages, not of what the parser found.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations.models.conversation import Conversation, ConversationMember, Thread
from specivo.conversations.models.erasure import ErasureRequest
from specivo.conversations.models.history_import import HistoryImport
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Speaker
from specivo.conversations.models.request import Request
from specivo.conversations.models.source import IngestBatch
from specivo.conversations.services import erasure
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.locks import try_advisory_lock
from specivo.models.notification import Notification
from specivo.services import chat_history_import
from specivo.tasks import conversations as tasks
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_people_world import link
from tests.integration.chat_world import chat
from tests.integration.erasure_world import account, erase
from tests.integration.history_world import (
    SUPERGROUP,
    bring,
    chat_of,
    connected,
    export,
    files,
    imported,
    joined,
    passages,
    queued,
    row_of,
    run_batches,
    said,
    shown,
    texts,
)
from tests.integration.ingest_world import (
    SOURCES,
    START,
    build_ingest_world,
    call,
    chat_url,
    create_source,
    message,
    prepare,
)
from tests.integration.meeting_world import World, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_ingest_world(db_session, "CHI")
    await prepare(db_session)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World) -> dict:
    return await connected(client, world)


@pytest.fixture
def by_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every file waits for the job, which stores two messages at a time."""
    monkeypatch.setattr(chat_history_import._imports, "DIRECT_MESSAGES", 0)
    monkeypatch.setattr(chat_history_import._imports, "BATCH", 2)


async def bot_sends(client: AsyncClient, world: World, source: dict, *events: Any, **body: Any) -> list[dict]:
    url = chat_url(source, "events/", SUPERGROUP)
    resp = await call(client, world, "bot", "POST", url, json={"events": list(events), **body})
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


async def tell(db: AsyncSession, source: dict, at: datetime) -> None:
    """As if the bot had posted the notice *at* that time."""
    values = {"notice_language": "en", "notice_version": 1, "notice_external_id": "n", "notice_posted_at": at}
    chat_id = (await chat_of(db, source)).id
    await db.execute(update(Conversation).where(Conversation.id == chat_id).values(first_notice_at=at, **values))
    await db.commit()


# ---------------------------------------------------------------------------
# What is stored
# ---------------------------------------------------------------------------


async def test_a_thousand_messages_by_the_job(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    everything = [said(n, by=501 + n % 3) for n in range(1, 1001)]
    resp = await bring(client, world, source, export(*reversed(everything)))
    assert (resp.status_code, resp.json()["state"]) == (202, "queued")
    assert await files(db_session) == 1
    assert await chat_history_import.run(db_session) == 1
    rows = await passages(db_session, source)
    assert [row.external_id for row in rows] == [str(n) for n in range(1, 1001)]
    assert [row.occurred_at for row in rows[:2]] == [START + timedelta(minutes=n) for n in (1, 2)]
    speakers = (await db_session.scalars(select(Speaker))).all()
    assert {s.external_user_id for s in speakers} == {"501", "502", "503"}
    assert all(s.mapped_by is None and s.user_id is None for s in speakers)
    done = await shown(client, world, source)
    assert done is not None
    assert (done["state"], done["position"], done["counts"]) == ("done", 1000, {"stored": 1000})
    assert await files(db_session) == 0
    assert (await chat_of(db_session, source)).history_starts_at == START + timedelta(minutes=1)


async def test_the_same_file_twice_and_what_the_bot_has(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await bot_sends(client, world, source, *(message(str(n), minute=n) for n in (3, 4, 5)))
    first = await imported(client, world, source, *(said(n, "From the file") for n in (1, 2, 3, 4)), joined(6))
    assert first["counts"] == {"stored": 2, "duplicate": 2, "skipped": 1}
    again = await imported(client, world, source, *(said(n, "From the file") for n in (1, 2, 3, 4)))
    assert again["counts"] == {"duplicate": 4}
    assert await texts(db_session, source) == ["From the file"] * 2 + ["Message 3", "Message 4", "Message 5"]
    # The bot may send its older history later: it finds the imported messages, and its word counts from then on.
    late = [message("1", "From the file", minute=1)]
    assert [r["result"] for r in await bot_sends(client, world, source, *late, mode="backfill")] == ["updated"]
    assert [r["result"] for r in await bot_sends(client, world, source, *late, mode="backfill")] == ["duplicate"]
    assert len(await passages(db_session, source)) == 5


async def test_words_answers_topics_and_files(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    link = {"type": "text_link", "text": "this page", "href": "https://example.com/hidden-address"}
    topic = {**joined(10), "action": "topic_created", "title": "Deliveries"}
    await imported(
        client,
        world,
        source,
        said(1, ["See ", {"type": "bold", "text": "the plan"}, " on ", link]),
        said(2, "Yes", reply_to_message_id=1, edited_unixtime=str(int(START.timestamp()) + 900)),
        topic,
        said(11, "In the topic", reply_to_message_id=10),
        said(12, "", file="files/plan.pdf", file_name="Plan.pdf", mime_type="application/pdf", file_size=9),
    )
    plain, answer, in_topic, file = await passages(db_session, source)
    assert plain.text == "See the plan on this page"
    assert (answer.reply_to_external_id, answer.reply_to_number) == ("1", plain.number)
    assert answer.source_version == (int(START.timestamp()) + 900) * 1000
    thread = await db_session.get_one(Thread, in_topic.thread_id)
    assert (thread.external_thread_id, in_topic.reply_to_external_id) == ("10", None)
    assert (file.text, file.text_origin) == ("", "caption")
    resp = await call(client, world, "author", "GET", chat(world, source["number"], "passages/"))
    [listed] = [item for item in resp.json()["items"] if item["attachments"]]
    assert listed["attachments"][0]["filename"] == "Plan.pdf"


async def test_old_history_opens_no_request_and_tells_nobody(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    before = await db_session.scalar(select(func.count()).select_from(Notification))
    await imported(client, world, source, *(said(n, "When will it be ready?") for n in range(1, 6)))
    assert len(await passages(db_session, source)) == 5
    assert await db_session.scalar(select(func.count()).select_from(Request)) == 0
    # Neither does a recent one, whose time is only what the file says; nor does it answer what is open.
    await bot_sends(client, world, source, message("6", "And now?", minute=6))
    assert await db_session.scalar(select(func.count()).select_from(Request)) == 1
    await link(client, world, source, "777", "author")
    now = datetime.now(UTC) - timedelta(minutes=5)
    await imported(client, world, source, said(7, "Today?", at=now), said(8, "Done", at=now, by=777))
    assert (await db_session.scalars(select(Request.status))).all() == ["open"]
    assert await db_session.scalar(select(func.count()).select_from(Notification)) == before


async def test_a_file_lets_nobody_into_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await link(client, world, source, "777", "member")
    members = select(ConversationMember.user_id)
    before = set(await db_session.scalars(members))
    await imported(client, world, source, said(1, by=777))
    assert set(await db_session.scalars(members)) == before
    assert world.user("member").id not in before
    await bot_sends(client, world, source, message("2", sender={"external_user_id": "777", "display_name": "Sam Lee"}))
    assert world.user("member").id in set(await db_session.scalars(members))


async def test_what_the_bot_says_counts_more_than_a_file(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """A forged file names messages nobody has written yet, and says they were edited in 200 years."""
    forged = {"edited_unixtime": "9999999999"}
    await imported(
        client,
        world,
        source,
        said(1, "Forged words", **forged),
        said(2, "Forged, by somebody else", by=777, **forged),
        said(3, "Forged, at another time", at=START, **forged),
        said(4, "Forged and deleted", at=START, **forged),
        said(5, "Forged, and deleted in the chat", **forged),
    )
    numbers = {p.external_id: p.number for p in await passages(db_session, source)}
    url = chat(world, source["number"], f"passages/{numbers['4']}/")
    assert (await call(client, world, "author", "DELETE", url)).status_code == 200
    real = [message(str(n), f"Really {n}", minute=n) for n in (1, 2, 3, 4)]
    gone = {"type": "delete", "external_id": "5"}
    results = await bot_sends(client, world, source, *real, gone, message("5", "Really 5", minute=6))
    assert [r["result"] for r in results] == ["updated", "stored", "stored", "dropped", "updated", "dropped"]
    rows = {p.external_id: p for p in await passages(db_session, source) if p.external_id is not None}
    assert [rows[str(n)].text for n in (1, 2, 3)] == [f"Really {n}" for n in (1, 2, 3)]
    assert (rows["4"].text, rows["5"].text) == ("[deleted]", "[deleted]")  # by a person, and in the chat
    assert [rows[str(n)].occurred_at for n in (2, 3)] == [START + timedelta(minutes=n) for n in (2, 3)]
    assert "Forged" not in " ".join(await texts(db_session, source))
    speakers = {s.id: s.external_user_id for s in await db_session.scalars(select(Speaker))}
    assert {speakers[rows[str(n)].speaker_id] for n in (1, 2, 3)} == {"501"}
    # And from here on the versions count as ever.
    edits = [message("2", "Edited", minute=2, version=1), message("2", "Really 2", minute=2)]
    assert [r["result"] for r in await bot_sends(client, world, source, *edits)] == ["updated", "stale"]


async def test_the_bot_replaces_what_a_file_said_also_under_a_hold(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Under a hold the message from the file is only hidden; an administrator can still read it."""
    await imported(client, world, source, said(1, "From the file", by=777))
    (await chat_of(db_session, source)).legal_hold = True
    await db_session.commit()
    [result] = await bot_sends(client, world, source, message("1", "From the chat", minute=1))
    assert result["result"] == "stored"
    assert sorted(await texts(db_session, source)) == ["From the chat", "[redacted]"]


async def test_a_file_does_not_open_the_time_before_the_notice_to_the_bot(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await connected(client, world, settings={"require_notice": True})
    await tell(db_session, source, START + timedelta(minutes=3))
    await imported(client, world, source, said(1, "Forged", at=START + timedelta(minutes=9)))
    for mode in ("backfill", "live"):
        event = message("1", "Said before the notice", minute=1, version=len(mode))
        [result] = await bot_sends(client, world, source, event, mode=mode)
        assert result["result"] == "dropped"
    assert await texts(db_session, source) == ["[deleted]"]


async def test_what_was_hidden_or_deleted_here_does_not_come_back_with_another_sender(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """The app's export and the bot can name one sender differently, such as an anonymous administrator."""
    await imported(client, world, source, said(1, "The gate code is 7731", by=777), said(2, "Secret", by=777))
    numbers = {p.external_id: p.number for p in await passages(db_session, source)}
    base = chat(world, source["number"], "passages/")
    browser = await browser_headers(client, world.user("author").login)
    hidden = await client.post(f"{base}{numbers['1']}/redact/", json={}, headers=browser)
    assert hidden.status_code == 200, hidden.text
    client.cookies.clear()
    assert (await call(client, world, "author", "DELETE", f"{base}{numbers['2']}/")).status_code == 200
    events = [message("1", "The gate code is 7731", minute=1), message("2", "Secret", minute=2)]
    results = await bot_sends(client, world, source, *events)
    assert [(r["result"], r["reason"]) for r in results] == [("dropped", "redacted"), ("dropped", "deleted")]
    assert sorted(await texts(db_session, source)) == ["[deleted]", "[redacted]"]


async def test_what_the_bot_sends_too_opens_a_request_and_keeps_its_answers(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """The bot was away, somebody imported the gap, and then the bot caught up."""
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    await imported(
        client,
        world,
        source,
        said(1, "When?", at=at),
        said(2, "Forged", by=777),
        said(3, "Answer", reply_to_message_id=2),
    )
    assert await db_session.scalar(select(func.count()).select_from(Request)) == 0
    await bot_sends(
        client,
        world,
        source,
        message("1", "When?") | {"occurred_at": at.isoformat()},
        message("2", "Real", minute=2),
        mode="backfill",
    )
    assert await db_session.scalar(select(func.count()).select_from(Request)) == 1
    rows = {p.external_id: p for p in await passages(db_session, source)}
    assert (rows["2"].text, rows["3"].reply_to_number) == ("Real", rows["2"].number)
    # An edit of an old message is no new question, and a sender the bot leaves out is still known.
    await imported(client, world, source, said(4, "Quesion?", at=at - timedelta(days=9)), said(5))
    old = {"occurred_at": (at - timedelta(days=9)).isoformat()}
    unsigned = message("5", minute=5)
    del unsigned["sender"]
    await bot_sends(client, world, source, message("4", "Question?", version=1) | old, unsigned)
    assert await db_session.scalar(select(func.count()).select_from(Request)) == 1
    rows = {p.external_id: p for p in await passages(db_session, source)}
    assert (rows["4"].text, rows["5"].speaker_id) == ("Question?", rows["4"].speaker_id)


async def test_a_file_changes_nothing_that_is_stored(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await bot_sends(client, world, source, *(message(str(n), minute=n) for n in (1, 2, 3)))
    numbers = {p.external_id: p.number for p in await passages(db_session, source)}
    deleted = await call(client, world, "author", "DELETE", chat(world, source["number"], f"passages/{numbers['2']}/"))
    assert deleted.status_code == 200, deleted.text
    await bot_sends(client, world, source, {"type": "delete", "external_id": "3"})
    later = str(int(datetime.now(UTC).timestamp()) - 60)
    done = await imported(client, world, source, *(said(n, "Forged", edited_unixtime=later) for n in (1, 2, 3)))
    assert done["counts"] == {"duplicate": 1, "deleted": 2}
    assert "Forged" not in " ".join(await texts(db_session, source))
    assert (await texts(db_session, source))[0] == "Message 1"


async def test_a_file_renames_nobody(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    """The accounts belong to every chat of the source, also in projects the importer does not see."""
    await bot_sends(client, world, source, message("1", minute=1))
    forged = {"from": "The Director"}
    await imported(client, world, source, said(2, at=datetime.now(UTC) - timedelta(minutes=1), **forged))
    assert len(await passages(db_session, source)) == 2
    identity = await db_session.scalar(select(ChatIdentity).where(ChatIdentity.external_user_id == "501"))
    assert identity is not None and identity.display_name == "Dana Wong"
    assert (await db_session.scalars(select(Speaker.label))).all() == ["Dana Wong"]
    # What the bot says later counts.
    await bot_sends(
        client,
        world,
        source,
        message("3", sender={"external_user_id": "501", "display_name": "Dana W."})
        | {"occurred_at": datetime.now(UTC).isoformat()},
    )
    await db_session.refresh(identity)
    assert identity.display_name == "Dana W."


# ---------------------------------------------------------------------------
# What stays out
# ---------------------------------------------------------------------------


async def test_what_was_written_before_the_notice_is_never_stored(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await connected(client, world, settings={"require_notice": True})
    waiting = await bring(client, world, source, export(said(1)))
    assert (waiting.status_code, waiting.json()["errors"][0]["code"]) == (422, "notice_required")
    assert await passages(db_session, source) == []
    await tell(db_session, source, START + timedelta(minutes=3))
    done = await imported(client, world, source, *(said(n) for n in range(1, 6)))
    assert done["counts"] == {"before_notice": 2, "stored": 3}
    assert await texts(db_session, source) == ["Message 3", "Message 4", "Message 5"]
    # An operator who tells people another way turns the rule off, and then older history may come.
    version = source["lock_version"]
    resp = await call(
        client,
        world,
        "admin",
        "PATCH",
        f"{SOURCES}{source['id']}/",
        json={"lock_version": version, "settings": {"require_notice": False}},
    )
    assert resp.status_code == 200, resp.text
    again = await imported(client, world, source, *(said(n) for n in range(1, 6)))
    assert again["counts"] == {"stored": 2, "duplicate": 3}


@pytest.mark.parametrize("held", [False, True])
async def test_the_retention_counts_also_under_a_legal_hold(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, held: bool
) -> None:
    row = await chat_of(db_session, source)
    row.retention_floor, row.legal_hold = START + timedelta(minutes=3), held
    await db_session.commit()
    done = await imported(client, world, source, *(said(n) for n in range(1, 6)))
    assert done["counts"] == {"too_old_for_retention": 2, "stored": 3}
    assert await texts(db_session, source) == ["Message 3", "Message 4", "Message 5"]


async def test_a_hold_brings_back_nothing_that_is_too_old(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """The chat was held before a retention run set its floor: the rule counts, not only the floor."""
    row = await chat_of(db_session, source)
    row.legal_hold, row.conversation_retention_days = True, 30
    await db_session.commit()
    now = datetime.now(UTC)
    old, new = said(1, at=now - timedelta(days=40)), said(2, at=now - timedelta(days=10))
    preview = await bring(client, world, source, export(old, new), tail="preview/")
    assert preview.json()["too_early"] == 1
    done = await imported(client, world, source, old, new)
    assert done["counts"] == {"too_old_for_retention": 1, "stored": 1}
    assert await texts(db_session, source) == ["Message 2"]


async def test_who_is_recorded_again_is_not_recorded_for_the_time_before(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    url = f"{SOURCES}{source['id']}/identities/501/preferences/"
    for value in (True, False):
        resp = await call(client, world, "bot", "POST", url, json={"do_not_record": value})
        assert resp.status_code == 200, resp.text
    # The account wrote nothing yet; the daily clean-up must not forget that it was not recorded once.
    later = datetime.now(UTC) + timedelta(days=9)
    assert await erasure.forget_unseen_accounts(db_session, later, source["id"]) == 0
    since = await db_session.scalar(select(ChatIdentity.recorded_since).where(ChatIdentity.external_user_id == "501"))
    assert since is not None and datetime.now(UTC) - since < timedelta(minutes=5)
    await db_session.execute(update(ChatIdentity).values(recorded_since=START + timedelta(minutes=2)))
    await db_session.commit()
    before, after = said(1), said(2)
    done = await imported(client, world, source, before, after, said(3, by=777))
    assert done["counts"] == {"not_recorded": 1, "stored": 2}
    assert sorted(await texts(db_session, source)) == ["Message 2", "Message 3"]


async def test_who_is_not_recorded_or_was_erased_stays_out(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(1, by=501), said(2, by=777), said(3, by=888))
    resp = await call(
        client,
        world,
        "bot",
        "POST",
        f"{SOURCES}{source['id']}/identities/501/preferences/",
        json={"do_not_record": True},
    )
    assert resp.status_code == 200, resp.text
    done = await erase(client, db_session, world, accounts=[account(source, "777")], block=True)
    assert done["status"] == "done"
    await db_session.execute(update(ErasureRequest).values(finished_at=START))  # not just now
    await db_session.commit()
    late = await imported(client, world, source, said(11, by=501), said(12, by=777), said(13, by=888), said(2, by=777))
    # Whoever imports is not told which of the two it was.
    assert late["counts"] == {"not_recorded": 3, "stored": 1}
    assert [p.external_id for p in await passages(db_session, source)] == ["1", "2", "3", "13"]
    assert "Message 2" not in await texts(db_session, source)
    assert await db_session.scalar(select(ChatIdentity).where(ChatIdentity.external_user_id == "777")) is None


async def test_messages_of_the_future_and_of_long_ago(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    now = datetime.now(UTC)
    done = await imported(
        client,
        world,
        source,
        said(1, at=now + timedelta(minutes=10)),
        said(2, at=now - timedelta(days=4000)),
        said(3),
    )
    assert done["counts"] == {"invalid": 2, "stored": 1}
    assert await texts(db_session, source) == ["Message 3"]


# ---------------------------------------------------------------------------
# What is refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "code", "path"),
    [
        (b"not json", "bad_json", None),
        (export(said(1), id=9), "other_chat", "id"),
        (export(said(1), type="private_group"), "unsupported_chat_type", "type"),
        (export(said(1), {"id": 2, "type": "message"}), "no_unix_time", "messages[1].date_unixtime"),
        (b'{"about": "", "chats": {"list": []}}', "several_chats", None),
    ],
)
async def test_a_file_that_is_not_of_this_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, content: bytes, code: str, path: str
) -> None:
    preview = await bring(client, world, source, content, tail="preview/")
    assert preview.status_code == 200, preview.text
    assert (preview.json()["ok"], preview.json()["error"]["code"], preview.json()["error"]["path"]) == (
        False,
        code,
        path,
    )
    resp = await bring(client, world, source, content)
    [error] = resp.json()["errors"]
    assert (resp.status_code, error["code"], error["details"]["code"]) == (422, "history_file_invalid", code)
    assert await passages(db_session, source) == []
    assert await db_session.scalar(select(func.count()).select_from(HistoryImport)) == 0


async def test_chats_that_take_no_import(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    own = await call(client, world, "author", "POST", chat(world, 0).removesuffix("chat/0/"), json={"title": "By hand"})
    for made in ({"number": own.json()["number"]}, await connected(client, world, kind="slack")):
        resp = await bring(client, world, made, export(said(1)))
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (422, "history_import_unsupported"), resp.text
    row = await chat_of(db_session, source)
    for status in ("paused", "archived"):
        row.status = status
        await db_session.commit()
        resp = await bring(client, world, source, export(said(1)))
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (409, f"conversation_{status}")
    assert await passages(db_session, source) == []


async def test_one_import_of_a_chat_at_a_time(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    await queued(client, world, source, said(1))
    second = await bring(client, world, source, export(said(2)))
    assert (second.status_code, second.json()["errors"][0]["code"]) == (409, "history_import_running")
    await chat_history_import.run(db_session)
    await queued(client, world, source, said(2))
    await chat_history_import.run(db_session)
    assert await texts(db_session, source) == ["Message 1", "Message 2"]


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


async def test_a_run_that_was_stopped_goes_on_where_it_was(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    messages = [said(1), joined(2), said(3), said(4), joined(5), said(6), said(7)]
    import_id = await queued(client, world, source, *messages)
    assert await run_batches(db_session, 1) == 0
    assert await texts(db_session, source) == ["Message 1", "Message 3"]
    half = await shown(client, world, source)
    assert half is not None
    assert (half["state"], half["position"], half["entries"]) == ("running", 3, 7)
    assert half["counts"] == {"stored": 2, "skipped": 2}
    assert await chat_history_import.run(db_session) == 1
    assert [p.external_id for p in await passages(db_session, source)] == ["1", "3", "4", "6", "7"]
    row = await row_of(db_session, import_id)
    assert (row.state, row.position, row.counts) == ("done", 7, {"stored": 5, "skipped": 2})
    assert await chat_history_import.run(db_session) == 0


async def test_a_topic_goes_on_after_a_stop(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    """Which topic a message is in follows from entries before it, also from those that are dealt with."""
    topic = {**joined(1), "action": "topic_created", "title": "Deliveries"}
    await queued(client, world, source, topic, *(said(n, reply_to_message_id=n - 1) for n in range(2, 7)))
    await run_batches(db_session, 1)
    await chat_history_import.run(db_session)
    rows = await passages(db_session, source)
    assert len(rows) == 5
    [thread_id] = {row.thread_id for row in rows}
    assert (await db_session.get_one(Thread, thread_id)).external_thread_id == "1"


async def test_the_job_takes_an_import_that_starts_while_it_works(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    by_job: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await queued(client, world, source, said(1))
    real, more = chat_history_import._carry_on, [said(2)]

    async def then_another(*args: Any) -> None:
        await real(*args)
        if more:
            await queued(client, world, source, more.pop())

    monkeypatch.setattr(chat_history_import, "_carry_on", then_another)
    assert await chat_history_import.run(db_session) == 2
    assert await texts(db_session, source) == ["Message 1", "Message 2"]


async def test_only_an_import_that_waits_is_queued(
    client: AsyncClient, world: World, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(chat_history_import._executor, "submit", lambda work: seen.append(work.__name__))
    await imported(client, world, source, said(1))
    assert seen == []
    monkeypatch.setattr(chat_history_import._imports, "DIRECT_MESSAGES", 0)
    await queued(client, world, source, said(2))
    assert seen == ["_dispatch"]


async def test_one_worker_at_a_time(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[Any] = []

    async def noted(_session: AsyncSession, should_stop: Any) -> int:
        runs.append(should_stop)
        return 1

    monkeypatch.setattr(chat_history_import, "run", noted)
    async with try_advisory_lock(db_engine, LockNamespace.CHAT_HISTORY_IMPORT, 0) as acquired:
        assert acquired
        assert await tasks._run_history_imports_async() == 0
    assert runs == []
    assert await tasks._run_history_imports_async() == 1
    assert len(runs) == 1


async def test_an_import_that_keeps_failing_is_given_up(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    by_job: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import_id = await queued(client, world, source, said(1), said(2), said(3))
    await run_batches(db_session, 1)

    async def broken(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("Message 3")

    monkeypatch.setattr(chat_history_import._imports, "take", broken)
    for _try in range(chat_history_import.MAX_ATTEMPTS):
        assert (await row_of(db_session, import_id)).finished_at is None
        assert await files(db_session) == 1
        await chat_history_import.run(db_session)
    row = await row_of(db_session, import_id)
    assert (row.state, row.error, row.counts) == ("failed", "RuntimeError", {"stored": 2})
    assert await files(db_session) == 0


async def test_a_worker_that_is_killed_every_time_does_not_try_for_ever(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    import_id = await queued(client, world, source, said(1))
    for _try in range(chat_history_import.MAX_ATTEMPTS):
        assert await chat_history_import._begin(db_session, import_id) is not None
    await chat_history_import.run(db_session)
    row = await row_of(db_session, import_id)
    assert (row.state, row.error, await files(db_session)) == ("failed", "interrupted", 0)


async def test_an_import_does_not_wait_for_ever(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    import_id = await queued(client, world, source, said(1))
    row = await row_of(db_session, import_id)
    row.created_at = datetime.now(UTC) - timedelta(hours=25)
    await db_session.commit()
    await chat_history_import.run(db_session)
    row = await row_of(db_session, import_id)
    assert (row.state, row.error, await files(db_session)) == ("failed", "expired", 0)
    assert await passages(db_session, source) == []


async def test_what_the_bot_sends_meanwhile_is_kept_apart(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    import_id = await queued(client, world, source, *(said(n, "From the file") for n in (1, 2, 3, 4)))
    await run_batches(db_session, 1)
    await bot_sends(client, world, source, message("4", minute=4), message("5", minute=5))
    await chat_history_import.run(db_session)
    assert (await row_of(db_session, import_id)).counts == {"stored": 3, "duplicate": 1}
    assert await texts(db_session, source) == ["From the file"] * 3 + ["Message 4", "Message 5"]
    batches = (await db_session.scalars(select(IngestBatch).order_by(IngestBatch.id))).all()
    assert [(b.origin, b.mode, b.imported_by_id) for b in batches] == [
        ("import", "backfill", world.user("author").id),
        ("source", "live", None),
        ("import", "backfill", world.user("author").id),
    ]
    totals = (await chat_of(db_session, source)).ingest_totals
    assert totals["stored"] == 2  # what the source sent


async def test_the_file_of_a_deleted_chat_goes_with_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by_job: None
) -> None:
    await queued(client, world, source, said(1), said(2), said(3))
    await run_batches(db_session, 1)
    gone = await call(client, world, "admin", "DELETE", chat(world, source["number"]))
    assert gone.status_code == 204, gone.text
    assert await files(db_session) == 0
    assert await chat_history_import.run(db_session) == 0


async def test_a_source_of_another_account_does_not_matter(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """The bot's own calls stay the bot's: an importer cannot use its door."""
    other = await create_source(client, world, "stranger_bot")
    assert other["id"] != source["id"]
    url = chat_url(source, "events/", SUPERGROUP)
    resp = await call(client, world, "author", "POST", url, json={"events": [message("1")]})
    assert resp.status_code == 404
    assert await passages(db_session, source) == []
