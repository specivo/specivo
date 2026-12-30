"""The texts of the recording notice: defaults, versions, languages, placeholders, and who may change them."""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.notice import NoticeText
from specivo.conversations.services import notice_texts
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from tests.integration.ingest_world import SOURCES, build_ingest_world, create_source
from tests.integration.meeting_world import World, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TEXTS = "/api/v1/admin/conversations/notice-texts/"
SETTINGS = "/api/v1/admin/conversations/notice-settings/"
DETAILS = {"organisation": "Acme Harbour", "contact": "privacy@acme.example"}
THAI = "แชตนี้มีการบันทึก ติดต่อ [contact]"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "NTX")


@pytest.fixture
async def source(client: AsyncClient, world: World) -> dict:
    return await create_source(client, world)


async def _fill(client: AsyncClient, world: World, **changes: str) -> Response:
    return await call(client, world, "admin", "PUT", SETTINGS, json={**DETAILS, **changes})


async def _publish(client: AsyncClient, world: World, language: str, text: str) -> Response:
    return await call(client, world, "admin", "POST", TEXTS, json={"language": language, "text": text})


async def _notice(
    client: AsyncClient, world: World, source: dict, lang: str | None = None, who: str = "bot"
) -> Response:
    query = f"?lang={lang}" if lang is not None else ""
    return await call(client, world, who, "GET", f"{SOURCES}{source['id']}/notice/{query}")


async def _audited(db: AsyncSession) -> list[dict]:
    rows = await db.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "conversation_notice_changed")
        .order_by(SecurityAuditLog.id)
    )
    return [row.details for row in rows]


async def test_the_default_text_waits_for_who_records_and_whom_to_ask(
    client: AsyncClient, world: World, source: dict
) -> None:
    unfilled = await _notice(client, world, source)
    assert (unfilled.status_code, unfilled.json()["errors"][0]["code"]) == (409, "notice_incomplete")
    assert (await call(client, world, "admin", "GET", SETTINGS)).json() == {"organisation": None, "contact": None}

    # A value that looks like a placeholder is a value.
    assert (await _fill(client, world, contact="[organisation] desk")).status_code == 200
    given = (await _notice(client, world, source)).json()
    assert given["language"] == "en"
    assert "project workspace of Acme Harbour so that" in given["text"]
    assert given["text"].endswith("Questions: [organisation] desk.")


async def test_a_notice_comes_in_the_language_asked_for_or_the_default(
    client: AsyncClient, world: World, source: dict
) -> None:
    await _fill(client, world)
    before = (await _notice(client, world, source, "th")).json()
    assert before["language"] == "en"  # nobody has written a Thai text
    made = await _publish(client, world, "th", THAI)
    assert (made.status_code, made.json()["version"], made.json()["active"]) == (201, 1, True)
    thai = (await _notice(client, world, source, "th")).json()
    assert thai == {"language": "th", "version": 1, "text": "แชตนี้มีการบันทึก ติดต่อ privacy@acme.example"}
    assert (await _notice(client, world, source, "TH_th")).json() == thai
    for other in (None, "", "xx", "%00[;"):
        assert (await _notice(client, world, source, other)).json()["language"] == "en", other


async def test_the_instance_language_is_the_fallback(
    client: AsyncClient, world: World, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fill(client, world)
    await _publish(client, world, "th", THAI)
    monkeypatch.setattr(notice_texts, "instance_language", lambda: "th")
    assert (await _notice(client, world, source, "xx")).json()["language"] == "th"
    assert (await _notice(client, world, source, "en")).json()["language"] == "en"


async def test_only_translated_languages_get_a_default(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession
) -> None:
    words = {"th": "ข้อความ [contact]"}
    monkeypatch.setattr(notice_texts, "_default_in", lambda language: words.get(language, "English [contact]"))
    listed = (await call(client, world, "admin", "GET", TEXTS)).json()["items"]
    assert [(i["language"], i["version"], i["text"], i["created_by"]) for i in listed] == [
        ("en", 1, "English [contact]", None),
        ("th", 1, "ข้อความ [contact]", None),
    ]
    await call(client, world, "admin", "GET", TEXTS)
    assert await db_session.scalar(select(func.count()).select_from(NoticeText)) == 2


async def test_a_new_text_is_the_next_version_and_the_old_one_stays(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    first = await _publish(client, world, "en", "We record.  \u202eAsk [contact].")
    assert (first.status_code, first.json()["version"]) == (201, 2)  # after the default
    assert first.json()["text"] == "We record. Ask [contact]."
    assert first.json()["created_by"]["id"] == world.user("admin").id
    same = await _publish(client, world, "en", "We record. Ask [contact].")
    assert (same.status_code, same.json()["version"]) == (200, 2)
    listed = (await call(client, world, "admin", "GET", f"{TEXTS}?language=en")).json()
    assert [(i["version"], i["active"]) for i in listed["items"]] == [(2, True), (1, False)]
    only = (await call(client, world, "admin", "GET", f"{TEXTS}?language=en&active=true")).json()
    assert (only["total_count"], only["items"][0]["version"]) == (1, 2)
    [row] = await _audited(db_session)
    assert (row["language"], row["version"]) == ("en", 2)
    assert "record" not in str(row)


async def test_a_changed_setting_makes_new_versions_of_the_texts_that_name_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _fill(client, world)
    await _publish(client, world, "th", THAI)
    english = (await _notice(client, world, source)).json()["version"]
    await _fill(client, world, organisation="Acme Port")
    assert (await _notice(client, world, source)).json()["version"] == english + 1
    assert (await _notice(client, world, source, "th")).json()["version"] == 1  # it names only the contact
    await _fill(client, world, organisation="Acme Port")
    assert (await _notice(client, world, source)).json()["version"] == english + 1
    rows = await _audited(db_session)
    # The default text of every translated language names the organisation too, so it gets a version as well.
    change = max(i for i, row in enumerate(rows) if "settings" in row)
    assert rows[change]["settings"] == ["organisation"]
    written = {row["language"]: row["version"] for row in rows[change + 1 :]}
    assert written["en"] == english + 1
    assert "th" not in written
    assert "Acme" not in str(rows)
    # Each version keeps the words that were posted.
    listed = (await call(client, world, "admin", "GET", f"{TEXTS}?language=en")).json()["items"]
    assert ["Acme Port" in listed[0]["filled_text"], "Acme Harbour" in listed[1]["filled_text"]] == [True, True]


async def test_a_change_no_text_uses_is_audited_too(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _publish(client, world, "en", "We record.")
    await _fill(client, world)
    rows = await _audited(db_session)
    assert [row["settings"] for row in rows if "settings" in row] == [["contact", "organisation"]]
    assert len([row for row in rows if row.get("language") == "en"]) == 1  # the text published above


@pytest.mark.parametrize(
    "body",
    [
        {"language": "en", "text": "x" * 2001},
        {"language": "en", "text": " \u200b\n "},
        {"language": "English", "text": "Hello"},
        {"language": "en", "text": "Hello", "version": 7},
        {"language": "en", "text": "Recorded by [organization]"},
        {"language": "en", "text": "Ask [ Contact ]"},
    ],
)
async def test_a_text_that_cannot_be_a_notice(client: AsyncClient, world: World, body: dict) -> None:
    assert (await call(client, world, "admin", "POST", TEXTS, json=body)).status_code == 422
    assert (await _fill(client, world, contact=" \u200b ")).status_code == 422


async def test_the_settings_change_only_where_the_notices_follow(client: AsyncClient, world: World) -> None:
    body = {"conversation_notice_contact": "x"}
    resp = await call(client, world, "admin", "PATCH", "/api/v1/admin/settings/", json=body)
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (422, "setting_managed_elsewhere")


async def test_only_administrators_change_notices(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    for who in ("manager", "author", "agent_for_author", "bot"):
        answers = [
            await call(client, world, who, "GET", TEXTS),
            await call(client, world, who, "POST", TEXTS, json={"language": "en", "text": "Mine"}),
            await call(client, world, who, "GET", SETTINGS),
            await call(client, world, who, "PUT", SETTINGS, json=DETAILS),
        ]
        assert [r.status_code for r in answers] == [403] * 4, who
    assert await db_session.scalar(select(func.count()).select_from(NoticeText)) == 0


async def test_only_the_sources_own_bot_gets_its_notice(client: AsyncClient, world: World, source: dict) -> None:
    await _fill(client, world)
    for who in ("admin", "author", "stranger_bot"):
        assert (await _notice(client, world, source, who=who)).status_code == 404, who
