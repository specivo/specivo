"""Two calls bring the same new message at once, on two connections: one passage, one key.

A second call in one session would only show that a session sees its own
writes. Committed for real (``serial``); the rows are deleted at the end.
The core ports are stand-ins: who may send is tested over REST.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import access as conversation_access
from specivo.conversations import api as conversations
from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.identity import IdentityMemory, LinkCode
from specivo.conversations.models.notice import NoticeText
from specivo.conversations.models.source import ConnectCode, Source
from specivo.conversations.schemas.chat_people import AccountLinkIn
from specivo.conversations.schemas.ingest import ChatUpsert
from specivo.conversations.schemas.notice import NoticeTextCreate
from specivo.conversations.services import ingest_access, one_time_codes
from specivo.core.exceptions import AppError
from specivo.services import acting_principal, request_credentials
from specivo.services.api_key_service import ApiKeyService
from specivo.services.conversation_ports import CorePeople
from specivo.services.conversation_request_settings import request_rules
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.ingest_world import CHAT_ID, message
from tests.integration.test_conversation_partition_attach import _ensure_chat, drop_chat_partitions

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_PROJECT = 9_238_000
_BOT = SimpleNamespace(id=9_238_001)
_USER = 9_238_002
_LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)
_LINK_CODE = "AAAAA-BBBBB-CCCCC-DDDDD-FFFFF"


@pytest.fixture
async def source_id(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(ingest_access, "LOCK_WAIT", "20s")  # the order is the subject, not the wait
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        source = Source(kind="telegram", name="Race", service_account_id=_BOT.id, settings={"require_notice": False})
        setup.add(source)
        await setup.flush()
        chat = await conversations.create(setup, project_id=_PROJECT, kind=conversations.KIND_CHAT, title="Race")
        chat.source_id, chat.external_chat_id = source.id, CHAT_ID
        await setup.commit()
        await _ensure_chat(setup, [])  # committed; dropped again below
        await setup.commit()
    access = MagicMock()
    access.principal.return_value = None
    access.module_enabled = AsyncMock(return_value=True)
    access.has_permission = AsyncMock(return_value=True)
    access.require_write = AsyncMock()
    access.refresh_write_actor = AsyncMock(side_effect=lambda _session, actor: actor)
    access.require_person = AsyncMock()
    access.person_allows = AsyncMock(return_value=True)
    access.lock_project = AsyncMock(return_value=True)
    access.account_holds = AsyncMock(return_value=True)
    access.audience = AsyncMock(return_value=SimpleNamespace(admins=set(), holders=set()))
    people = MagicMock(
        lock_users=AsyncMock(side_effect=lambda _s, ids, **_k: set(ids)),
        find_user=AsyncMock(return_value=_USER),
        display_name=AsyncMock(return_value="Dana Wong"),
        project_members=AsyncMock(return_value=set()),
        listable_user_ids=AsyncMock(side_effect=lambda _s, _viewers, ids: set(ids)),
    )
    journal = MagicMock(audit_ingest=AsyncMock(), audit=AsyncMock(), audit_source=AsyncMock(), changed=AsyncMock())
    journal.requests_over = AsyncMock()
    facts = MagicMock(
        retention_days=AsyncMock(return_value={}),
        facts=AsyncMock(return_value={_PROJECT: SimpleNamespace(key="RACE")}),
        search_config=AsyncMock(return_value="english"),
        request_rules=AsyncMock(return_value={_PROJECT: request_rules({})}),
    )
    try:
        with ports.override(access=access, journal=journal, facts=facts, people=people):
            yield source.id
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM conv.conversations WHERE project_id = :p"), {"p": _PROJECT})
            await conn.execute(text("DELETE FROM conv.project_counters WHERE project_id = :p"), {"p": _PROJECT})
            await conn.execute(text("DELETE FROM conv.sources WHERE id = :s"), {"s": source.id})
            await conn.execute(text("DELETE FROM conv.connect_codes WHERE project_id = :p"), {"p": _PROJECT})
            await conn.execute(text("DELETE FROM conv.link_codes WHERE user_id = :u"), {"u": _USER})
        async with AsyncSession(db_engine) as cleanup:
            await drop_chat_partitions(cleanup)
            await cleanup.commit()


async def _send(db_engine: AsyncEngine, source_id: int, events: list[Any]) -> list[str]:
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        out = await conversations.ingest_events(session, source_id, CHAT_ID, events, "live", _BOT)  # type: ignore[arg-type]
        await session.commit()
    return [r.result for r in out.results]


async def _counts(db_engine: AsyncEngine) -> tuple[int, int, int, int]:
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text(
                "SELECT (SELECT count(*) FROM conv.passages p WHERE p.conversation_id = c.id),"
                " (SELECT count(DISTINCT number) FROM conv.passages p WHERE p.conversation_id = c.id),"
                " (SELECT count(*) FROM conv.message_keys k WHERE k.conversation_id = c.id),"
                " (SELECT count(*) FROM conv.speakers s WHERE s.conversation_id = c.id)"
                " FROM conv.conversations c WHERE c.project_id = :p"
            ),
            {"p": _PROJECT},
        )
        return tuple(row.one())  # type: ignore[return-value]


async def test_two_calls_with_one_new_message_store_it_once(db_engine: AsyncEngine, source_id: int) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as first:
        out = await conversations.ingest_events(first, source_id, CHAT_ID, [message("1")], "live", _BOT)  # type: ignore[arg-type]
        second = asyncio.create_task(_send(db_engine, source_id, [message("1")]))
        await asyncio.sleep(0.5)
        assert not second.done()  # it waits for the first to commit
        await first.commit()
        assert await asyncio.wait_for(second, timeout=30) == ["duplicate"]
    assert [r.result for r in out.results] == ["stored"]
    assert await _counts(db_engine) == (1, 1, 1, 1)


async def test_two_client_messages_at_once_are_one_request(db_engine: AsyncEngine, source_id: int) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as first:
        await conversations.ingest_events(first, source_id, CHAT_ID, [message("1", minute=1)], "live", _BOT)  # type: ignore[arg-type]
        second = asyncio.create_task(_send(db_engine, source_id, [message("2", minute=2)]))
        await asyncio.sleep(0.5)
        assert not second.done()
        await first.commit()
        assert await asyncio.wait_for(second, timeout=30) == ["stored"]
    async with db_engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT first_number, last_number, status FROM conv.requests WHERE project_id = :p"), {"p": _PROJECT}
        )
        assert [tuple(row) for row in rows] == [(1, 2, "open")]


async def test_two_sweeps_at_once_remind_once(db_engine: AsyncEngine, source_id: int) -> None:
    """The second finds the chat taken, and later the level raised: nobody is told twice."""
    await _send(db_engine, source_id, [message("1", minute=1)])
    ports.access().audience = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(admins=set(), holders={_USER})
    )
    ports.facts().facts = AsyncMock(  # type: ignore[method-assign]
        return_value={_PROJECT: SimpleNamespace(key="RACE", active=True)}
    )
    ports.people().persons_of = AsyncMock(return_value={})  # type: ignore[method-assign]
    late = datetime(2027, 1, 1, tzinfo=UTC)
    async with (
        AsyncSession(db_engine, expire_on_commit=False) as first,
        AsyncSession(db_engine, expire_on_commit=False) as second,
    ):
        [chat_id] = await conversations.chat_reminders.chats_due(first, late)
        assert await conversations.chat_reminders.chats_due(second, late) == [chat_id]
        taken = await conversations.chat_reminders.take(first, chat_id, late)
        assert taken is not None and list(taken.levels.values()) == [1]
        assert await asyncio.wait_for(conversations.chat_reminders.take(second, chat_id, late), timeout=10) is None
        await first.commit()
        await second.rollback()
        assert await conversations.chat_reminders.take(second, chat_id, late) is None


async def test_the_gate_sees_a_notice_another_call_has_just_stored(db_engine: AsyncEngine, source_id: int) -> None:
    """Decided under the chat's lock: the waiting batch is judged by what the first call left, not by what it read."""
    sent_at = message("1")["occurred_at"]
    notice = {"type": "notice", "external_id": "n", "occurred_at": sent_at, "language": "en", "version": 1}
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        setup.add(
            NoticeText(language="en", version=1, text="We record.", filled_text="We record.", created_at=_LONG_AGO)
        )
        await setup.execute(update(Source).where(Source.id == source_id).values(settings={"require_notice": True}))
        await setup.commit()
    try:
        with pytest.raises(AppError) as refused:
            await _send(db_engine, source_id, [message("1")])
        assert refused.value.code == "notice_required"
        async with AsyncSession(db_engine, expire_on_commit=False) as first:
            told = [{**notice, "pinned": True}]
            await conversations.ingest_events(first, source_id, CHAT_ID, told, "live", _BOT)  # type: ignore[arg-type]
            second = asyncio.create_task(_send(db_engine, source_id, [message("1")]))
            await asyncio.sleep(0.5)
            assert not second.done()
            await first.commit()
            assert await asyncio.wait_for(second, timeout=30) == ["stored"]
        assert (await _counts(db_engine))[0] == 1
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM conv.notice_texts"))


async def test_texts_published_at_once_become_one_version_after_another(db_engine: AsyncEngine, source_id: int) -> None:
    async def _publish(words: str) -> int:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            data = NoticeTextCreate(language="th", text=words)
            row, _made = await conversations.notice_texts.publish(session, data, _BOT)  # type: ignore[arg-type]
            await session.commit()
            return row.version

    ports.facts().notice_details = AsyncMock(return_value={})  # type: ignore[method-assign]
    ports.journal().audit_notice_text = AsyncMock()  # type: ignore[method-assign]
    try:
        versions = sorted(await asyncio.gather(*(_publish(f"Text {n}") for n in range(4))))
        assert versions == list(range(versions[0], versions[0] + 4))
        async with db_engine.connect() as conn:
            active = await conn.execute(text("SELECT version FROM conv.notice_texts WHERE language = 'th' AND active"))
            assert [row[0] for row in active] == versions[-1:]
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM conv.notice_texts"))


async def test_many_calls_with_overlapping_batches_in_any_order(db_engine: AsyncEngine, source_id: int) -> None:
    events = [message(str(n), minute=n) for n in range(12)]
    batches = [events[:8], events[4:], events[::-1], events[2:10]]
    answers = await asyncio.gather(*(_send(db_engine, source_id, batch) for batch in batches))
    assert sum(answer.count("stored") for answer in answers) == 12
    assert {result for answer in answers for result in answer} == {"stored", "duplicate"}
    assert await _counts(db_engine) == (12, 12, 12, 1)


async def test_two_versions_at_once_end_with_the_higher(db_engine: AsyncEngine, source_id: int) -> None:
    await _send(db_engine, source_id, [message("1", "First.")])
    answers = await asyncio.gather(
        *(_send(db_engine, source_id, [message("1", f"Form {v}.", version=v)]) for v in (3, 1, 2))
    )
    assert all(answer[0] in {"updated", "stale"} for answer in answers)
    assert await _counts(db_engine) == (1, 1, 1, 1)
    async with db_engine.connect() as conn:
        kept = await conn.scalar(text("SELECT text FROM conv.passages WHERE project_id = :p"), {"p": _PROJECT})
    assert kept == "Form 3."


@pytest.mark.parametrize("known", [True, False])
async def test_a_deletion_wins_over_a_message_sent_at_the_same_time(
    db_engine: AsyncEngine, source_id: int, known: bool
) -> None:
    if known:
        await _send(db_engine, source_id, [message("1", "First.")])
    await asyncio.gather(
        _send(db_engine, source_id, [message("1", "Edited.", version=1)]),
        _send(db_engine, source_id, [{"type": "delete", "external_id": "1"}]),
        _send(db_engine, source_id, [message("1", "Edited again.", version=2)]),
    )
    async with db_engine.connect() as conn:
        texts = await conn.scalars(text("SELECT text FROM conv.passages WHERE project_id = :p"), {"p": _PROJECT})
        assert set(texts) <= {"[deleted]"}  # no row when the deletion came first
        words = await conn.scalar(
            text(
                "SELECT count(*) FROM conv.passage_revisions r JOIN conv.conversations c ON c.id = r.conversation_id"
                " WHERE c.project_id = :p AND (r.old_text <> '[deleted]' OR r.new_text <> '[deleted]')"
            ),
            {"p": _PROJECT},
        )
        state = await conn.scalar(
            text(
                "SELECT k.state FROM conv.message_keys k JOIN conv.conversations c ON c.id = k.conversation_id"
                " WHERE c.project_id = :p"
            ),
            {"p": _PROJECT},
        )
    assert (words, state) == (0, "deleted")


async def test_a_redaction_that_commits_first_guards_the_message_from_a_waiting_delete(
    db_engine: AsyncEngine, source_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete was allowed when it was sent; what it finds under the lock decides."""
    monkeypatch.setattr(conversation_access, "_require_opens", AsyncMock())  # who opens it is tested over REST
    ports.access().in_browser.return_value = False  # type: ignore[attr-defined]
    await _send(db_engine, source_id, [message("1", "The gate code is 7731.")])
    async with db_engine.begin() as conn:
        await conn.execute(
            text("""UPDATE conv.sources SET settings = '{"on_source_delete": "hide"}' WHERE id = :s"""),
            {"s": source_id},
        )

    async def delete() -> None:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            chat = await session.scalar(select(Conversation).where(Conversation.project_id == _PROJECT))
            assert chat is not None
            await conversations.delete_message(session, chat, 1, _BOT)  # type: ignore[arg-type]
            await session.commit()

    async with AsyncSession(db_engine, expire_on_commit=False) as first:
        event = {"type": "delete", "external_id": "1"}
        await conversations.ingest_events(first, source_id, CHAT_ID, [event], "live", _BOT)  # type: ignore[arg-type]
        waiting = asyncio.create_task(delete())
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await first.commit()
        with pytest.raises(AppError) as refused:
            await asyncio.wait_for(waiting, timeout=30)
    assert (refused.value.status_code, refused.value.code) == (403, "api_key_not_allowed")
    async with db_engine.connect() as conn:
        kept = await conn.scalar(
            text(
                "SELECT r.text FROM conv.passage_redactions r JOIN conv.conversations c ON c.id = r.conversation_id"
                " WHERE c.project_id = :p"
            ),
            {"p": _PROJECT},
        )
    assert kept == "The gate code is 7731."


async def test_a_call_waits_only_shortly_for_another_of_the_same_chat(
    db_engine: AsyncEngine, source_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest_access, "LOCK_WAIT", "200ms")
    async with AsyncSession(db_engine, expire_on_commit=False) as first:
        await conversations.ingest_events(first, source_id, CHAT_ID, [message("1")], "live", _BOT)  # type: ignore[arg-type]
        with pytest.raises(AppError) as busy:
            await asyncio.wait_for(_send(db_engine, source_id, [message("2")]), timeout=10)
        await first.commit()
    assert (busy.value.status_code, busy.value.code) == (429, "conversation_busy")
    assert busy.value.headers == {"Retry-After": "1"}
    assert await _send(db_engine, source_id, [message("2")]) == ["stored"]


async def test_one_code_for_two_chats_at_once_connects_one(db_engine: AsyncEngine, source_id: int) -> None:
    code = "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE"
    async with AsyncSession(db_engine) as setup:
        setup.add(
            ConnectCode(
                code_hash=one_time_codes.hash_code(code),
                project_id=_PROJECT,
                created_by_id=_BOT.id,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        await setup.commit()

    async def connect(chat_id: str) -> str:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            data = ChatUpsert(title="Race", connect_code=code)
            try:
                _chat, created = await conversations.upsert_source_chat(session, source_id, chat_id, data, _BOT)  # type: ignore[arg-type]
            except AppError as exc:
                return exc.code
            await session.commit()
            return "created" if created else "known"

    # One code for two chats: the first wins, and the second connects nothing.
    answers = await asyncio.gather(connect("-1"), connect("-2"))
    assert sorted(answers) == ["connect_code_invalid", "created"]
    async with db_engine.connect() as conn:
        made = await conn.scalar(
            text("SELECT count(*) FROM conv.conversations WHERE source_id = :s AND external_chat_id <> :c"),
            {"s": source_id, "c": CHAT_ID},
        )
    assert made == 1


async def _open_link_code(db_engine: AsyncEngine) -> None:
    async with AsyncSession(db_engine) as setup:
        code_hash = one_time_codes.hash_code(_LINK_CODE)
        setup.add(LinkCode(user_id=_USER, code_hash=code_hash, expires_at=datetime.now(UTC) + timedelta(minutes=5)))
        await setup.commit()


async def _link(session: AsyncSession, source_id: int, account: str = "501") -> str:
    data = AccountLinkIn(external_user_id=account, link_code=_LINK_CODE)
    try:
        await conversations.chat_accounts.link_with_code(session, source_id, data, _BOT)  # type: ignore[arg-type]
    except AppError as exc:
        return exc.code
    await session.commit()
    return "linked"


@pytest.mark.parametrize("link_first", [True, False])
async def test_a_link_and_the_accounts_first_message_at_once(
    db_engine: AsyncEngine, source_id: int, link_first: bool
) -> None:
    """Whichever commits first, the other sees it: the speaker is mapped and the user a member."""
    await _open_link_code(db_engine)

    async def message_side(session: AsyncSession) -> None:
        await conversations.ingest_events(session, source_id, CHAT_ID, [message("1")], "live", _BOT)  # type: ignore[arg-type]

    async def link_side(session: AsyncSession) -> None:
        data = AccountLinkIn(external_user_id="501", link_code=_LINK_CODE)
        await conversations.chat_accounts.link_with_code(session, source_id, data, _BOT)  # type: ignore[arg-type]

    first, second = (link_side, message_side) if link_first else (message_side, link_side)

    async def then() -> None:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            await second(session)
            await session.commit()

    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        await first(session)
        waiting = asyncio.create_task(then())
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await session.commit()
        await asyncio.wait_for(waiting, timeout=30)
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text(
                "SELECT s.user_id, s.mapped_by, m.role, m.origin FROM conv.speakers s"
                " JOIN conv.conversations c ON c.id = s.conversation_id"
                " LEFT JOIN conv.conversation_members m ON m.conversation_id = c.id AND m.user_id = s.user_id"
                " WHERE c.project_id = :p"
            ),
            {"p": _PROJECT},
        )
        assert tuple(row.one()) == (_USER, "auto", "member", "verified_identity")


async def test_one_link_code_for_two_accounts_at_once_links_one(db_engine: AsyncEngine, source_id: int) -> None:
    await _open_link_code(db_engine)

    async def link(account: str) -> str:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            return await _link(session, source_id, account)

    assert sorted(await asyncio.gather(link("501"), link("502"))) == ["link_code_invalid", "linked"]
    async with db_engine.connect() as conn:
        linked = await conn.scalar(
            text("SELECT count(*) FROM conv.identities WHERE source_id = :s AND user_id IS NOT NULL"),
            {"s": source_id},
        )
    assert linked == 1


async def test_a_batch_does_not_wait_for_the_delete_of_a_linked_user(db_engine: AsyncEngine, source_id: int) -> None:
    """A delete holds the user and then asks for the chat's rows; a batch waiting for the user would close a circle."""
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        user = UserFactory.build()
        setup.add(user)
        await setup.commit()
    real = CorePeople()
    ports.people().lock_users.side_effect = real.lock_users  # type: ignore[attr-defined]
    ports.people().find_user.return_value = user.id  # type: ignore[attr-defined]
    try:
        async with AsyncSession(db_engine) as setup:
            code_hash = one_time_codes.hash_code(_LINK_CODE)
            expires_at = datetime.now(UTC) + timedelta(minutes=5)
            setup.add(LinkCode(user_id=user.id, code_hash=code_hash, expires_at=expires_at))
            await setup.commit()
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            assert await _link(session, source_id) == "linked"
        async with db_engine.connect() as deleter:
            await deleter.execute(text("DELETE FROM users WHERE id = :u"), {"u": user.id})
            assert await asyncio.wait_for(_send(db_engine, source_id, [message("1")]), timeout=10) == ["stored"]
            await deleter.rollback()
        members = text(
            "SELECT count(*) FROM conv.conversation_members m JOIN conv.conversations c ON c.id = m.conversation_id"
            " WHERE c.project_id = :p"
        )
        async with db_engine.connect() as conn:
            assert await conn.scalar(members, {"p": _PROJECT}) == 0
        # The user is there after all: the next batch makes up for it.
        assert await _send(db_engine, source_id, [message("2", minute=1)]) == ["stored"]
        async with db_engine.connect() as conn:
            assert await conn.scalar(members, {"p": _PROJECT}) == 1
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user.id})
            await conn.execute(text("DELETE FROM conv.link_codes WHERE user_id = :u"), {"u": user.id})


async def test_a_rename_does_not_wait_for_the_clean_up_of_a_deleted_user(
    db_engine: AsyncEngine, source_id: int
) -> None:
    """The delete holds the speaker and then wants the account, which the batch holds."""
    await _send(db_engine, source_id, [message("1")])
    async with db_engine.connect() as deleter:
        await deleter.execute(
            text(
                "UPDATE conv.speakers SET user_id = NULL WHERE conversation_id IN"
                " (SELECT id FROM conv.conversations WHERE project_id = :p)"
            ),
            {"p": _PROJECT},
        )
        renamed = message("2", minute=1, sender={"external_user_id": "501", "display_name": "Dana Moon"})
        assert await asyncio.wait_for(_send(db_engine, source_id, [renamed]), timeout=10) == ["stored"]
        await deleter.rollback()
    renamed = message("3", minute=2, sender={"external_user_id": "501", "display_name": "Dana Moon"})
    await _send(db_engine, source_id, [renamed])
    async with db_engine.connect() as conn:
        label = await conn.scalar(
            text(
                "SELECT s.label FROM conv.speakers s JOIN conv.conversations c ON c.id = s.conversation_id"
                " WHERE c.project_id = :p"
            ),
            {"p": _PROJECT},
        )
    assert label == "Dana Moon"


async def test_a_link_change_forgets_what_a_running_mapping_remembers(db_engine: AsyncEngine, source_id: int) -> None:
    """A mapping by hand holds the chat and then writes the memory: the link waits for it, and forgets it."""
    await _open_link_code(db_engine)
    await _send(db_engine, source_id, [message("1")])
    async with AsyncSession(db_engine) as mapping, AsyncSession(db_engine, expire_on_commit=False) as session:
        await mapping.execute(
            text("SELECT id FROM conv.conversations WHERE project_id = :p FOR UPDATE"), {"p": _PROJECT}
        )
        linking = asyncio.create_task(_link(session, source_id))
        await asyncio.sleep(0.5)
        assert not linking.done()
        mapping.add(
            IdentityMemory(
                project_id=_PROJECT, source_id=source_id, external_user_id="501", external_participant_id=9_238_003
            )
        )
        await mapping.commit()
        assert await asyncio.wait_for(linking, timeout=30) == "linked"
    async with db_engine.connect() as conn:
        left = await conn.scalar(
            text("SELECT count(*) FROM conv.identity_memory WHERE source_id = :s"), {"s": source_id}
        )
    assert left == 0


async def test_the_recheck_of_a_batch_does_not_hold_up_the_next_sign_in(db_engine: AsyncEngine) -> None:
    """Authentication writes the time of use to the account and the key: a running batch must not lock them."""
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        user = ServiceAccountFactory.build(status="active")
        setup.add(user)
        await setup.flush()
        key, _raw = await ApiKeyService().create_key(setup, user.id, "race", check_scope_access=False)
        await setup.commit()
    touch = [
        text("UPDATE users SET last_login_at = now() WHERE id = :id").bindparams(id=user.id),
        text("UPDATE api_keys SET last_used_at = now() WHERE id = :id").bindparams(id=key.id),
    ]
    try:
        async with AsyncSession(db_engine) as batch, AsyncSession(db_engine) as sign_in:
            with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=user.id, api_key_id=key.id)):
                await request_credentials.recheck_caller(batch, user, None, hold=False)
            await sign_in.execute(text("SET LOCAL lock_timeout = '500ms'"))
            for statement in touch:
                await sign_in.execute(statement)
            await sign_in.rollback()
            await batch.rollback()
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM api_keys WHERE id = :id"), {"id": key.id})
            await conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user.id})
