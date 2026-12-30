"""Replacement clears transcript history without discarding import and redaction records."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import AsyncClient, Response
from sqlalchemy import Connection, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.passage import PassageRedaction, PassageRevision, PassageRevisionOriginal
from specivo.services import attachment_service, meeting_media_probe
from tests.fixtures import meeting_media as samples
from tests.integration.conversation_search_world import meeting_row
from tests.integration.erasure_world import admin_headers, legacy_transcript_replacement, tables_holding
from tests.integration.meeting_world import World, build_world, call
from tests.integration.test_meeting_transcript_redaction_api import _redact, _session
from tests.integration.test_meeting_transcript_review_api import _code, _edit, _history, _meeting_with, _passages, _vtt

pytestmark = [pytest.mark.integration, pytest.mark.serial]
MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0264_clear_replaced_transcript_history.py"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RTH")


async def _edited_transcript(client: AsyncClient, world: World, marker: str) -> int:
    number = await _meeting_with(client, world, ("Speaker A", f"Previous {marker} draft."), ("Speaker B", "Next."))
    response = await _edit(client, world, number, 1, "author", text=f"Revised {marker} draft. Please circulate.")
    assert response.status_code == 200, response.text
    base = f"{world.base}{number}/passages/1/"
    split = await call(client, world, "author", "POST", base + "split/", json={"at": len(f"Revised {marker} draft.")})
    assert split.status_code == 200, split.text
    merged = await call(client, world, "author", "POST", base + "merge/")
    assert merged.status_code == 200, merged.text
    redacted = await _redact(client, world, number, 1, await _session(client, world, "author"))
    assert redacted.status_code == 200, redacted.text
    return number


async def _replace(client: AsyncClient, world: World, number: int) -> Response:
    files = {"file": ("replacement.vtt", _vtt(("Speaker B", "A new transcript.")), "text/vtt")}
    return await client.post(
        f"{world.base}{number}/transcript/",
        headers=await admin_headers(client, world),
        files=files,
        data={"mode": "replace", "force_redactions": "true"},
    )


async def _set_hold(client: AsyncClient, world: World, number: int) -> None:
    resp = await client.put(f"{world.base}{number}/legal-hold/", headers=await admin_headers(client, world))
    assert resp.status_code == 200, resp.text


async def _assert_markers(db_session: AsyncSession, conversation_id: int) -> None:
    redaction = await db_session.scalar(
        select(PassageRedaction)
        .where(PassageRedaction.conversation_id == conversation_id)
        .execution_options(populate_existing=True)
    )
    assert redaction is not None and redaction.purged_at is not None
    assert (redaction.text, redaction.start, redaction.end, redaction.attachments) == (None, None, None, None)
    revision = await db_session.get_one(
        PassageRevision, (redaction.kind, redaction.revision_id), populate_existing=True
    )
    assert revision.details is not None and revision.details["purged"] is True
    assert (
        await db_session.scalar(
            select(PassageRevisionOriginal.revision_id).where(
                PassageRevisionOriginal.conversation_id == conversation_id
            )
        )
        is None
    )


async def test_replace_clears_edit_split_merge_and_redaction_text(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = "HISTORY-CLEAR-7K2P"
    monkeypatch.setattr(attachment_service, "_upload_dir", tmp_path / "attachments")
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    number = await _edited_transcript(client, world, marker)
    meeting = await meeting_row(db_session, world, number)
    files = {"file": ("call.mp3", samples.mp3(64 * 1024), "audio/mpeg")}
    media = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert media.status_code == 201, media.text
    assert any(table.startswith("conv.") for table in await tables_holding(db_session, marker))
    history_before = (await _history(client, world, number))["items"]

    replaced = await _replace(client, world, number)

    assert replaced.status_code == 201, replaced.text
    assert [table for table in await tables_holding(db_session, marker) if table.startswith("conv.")] == []
    await _assert_markers(db_session, meeting.id)
    history_after = (await _history(client, world, number))["items"]
    assert {row["action"] for row in history_after} == {"import", "edit_text", "split", "merge", "redact"}
    imports = [row for row in history_after if row["action"] == "import"]
    assert len(imports) == 2 and imports[0] == history_before[0]
    assert (await call(client, world, "participant", "GET", f"{world.base}{number}/media/stream/")).status_code == 404
    # The redaction is gone with the old words, but whoever could replace the transcript still can.
    files = {"file": ("replacement.vtt", _vtt(("Speaker B", "By the author.")), "text/vtt")}
    refused = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{number}/transcript/",
        files=files,
        data={"mode": "replace", "force_redactions": "true"},
    )
    assert refused.status_code == 403 and _code(refused) == "transcript_redactions_forbidden"
    assert (await _replace(client, world, number)).status_code == 201


async def test_clearing_a_hold_clears_the_history_it_kept(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "HISTORY-RELEASED-4T8W"
    number = await _edited_transcript(client, world, marker)
    with legacy_transcript_replacement(monkeypatch):
        assert (await _replace(client, world, number)).status_code == 201
    await _set_hold(client, world, number)
    assert "conv.passage_revision_originals" in await tables_holding(db_session, marker)

    headers = await admin_headers(client, world)
    released = await client.delete(f"{world.base}{number}/legal-hold/", headers=headers)

    assert released.status_code == 200, released.text
    assert [table for table in await tables_holding(db_session, marker) if table.startswith("conv.")] == []
    assert (await _replace(client, world, number)).status_code == 201


async def test_the_api_preview_says_replacement_deletes_history(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world)
    files = {"file": ("replacement.vtt", _vtt(("Speaker A", "New draft.")), "text/vtt")}
    preview = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/preview/", files=files)
    assert preview.status_code == 200 and preview.json()["deletes_history_on_replace"] is True
    assert len((await _history(client, world, number))["items"]) == 1
    # The same with a legal hold, which this reader may not know of.
    await _set_hold(client, world, number)
    held = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/preview/", files=files)
    assert held.json() == preview.json()


async def test_a_held_transcript_keeps_its_history(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
) -> None:
    marker = "HISTORY-HELD-8V5L"
    number = await _edited_transcript(client, world, marker)
    await _set_hold(client, world, number)
    before = (await _history(client, world, number))["items"]

    refused = await _replace(client, world, number)

    assert refused.status_code == 409 and _code(refused) == "conversation_on_hold"
    assert (await _history(client, world, number))["items"] == before
    assert "conv.passage_revision_originals" in await tables_holding(db_session, marker)


def _migrate(connection: Connection, operation: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        run_path(str(MIGRATION))[operation]()


async def test_migration_clears_old_replacements_only_and_can_run_twice(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markers = ("HISTORY-LEGACY-7B3R", "HISTORY-LEGACY-HELD-3M5R", "HISTORY-CURRENT-2G9D")
    first = await _edited_transcript(client, world, markers[0])
    held = await _edited_transcript(client, world, markers[1])
    await _edited_transcript(client, world, markers[2])
    with legacy_transcript_replacement(monkeypatch):
        assert (await _replace(client, world, first)).status_code == 201
        assert (await _replace(client, world, held)).status_code == 201
    await _set_hold(client, world, held)
    assert "conv.passage_revision_originals" in await tables_holding(db_session, markers[0])
    conversation = await meeting_row(db_session, world, first)
    current_number = next(iter(await _passages(client, world, first)))
    edited = await _edit(client, world, first, current_number, "author", text="Current text stays.")
    assert edited.status_code == 200, edited.text
    # What an undo writes after the replacement about a passage of the old transcript.
    late = PassageRevision(
        kind="meeting",
        id=uuid7_at(datetime.now(UTC)),
        conversation_id=conversation.id,
        passage_number=1,
        action="unredact",
        new_text=f"Late {markers[0]} words.",
    )
    db_session.add(late)
    await db_session.commit()

    for operation in ("upgrade", "downgrade", "upgrade"):
        await db_session.run_sync(lambda session, step=operation: _migrate(session.connection(), step))
        await _assert_markers(db_session, conversation.id)
        assert [table for table in await tables_holding(db_session, markers[0]) if table.startswith("conv.")] == []
        for marker in markers[1:]:
            assert "conv.passage_revision_originals" in await tables_holding(db_session, marker)
        history = (await _history(client, world, first))["items"]
        assert "A new transcript." in [row["old_text"] for row in history]
    assert (await _replace(client, world, first)).status_code == 201
