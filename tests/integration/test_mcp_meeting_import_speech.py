"""A Specivo Speech transcript through the ``meetings`` MCP toolset: dry run, import, map an unlisted speaker.

The world is :mod:`tests.integration.meeting_world` (prefix ``MSQ``). The
fixture is the one the parser's unit tests check against the published JSON
Schema, with one speaker id its ``speakers`` list lacks.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.meetings import (
    specivo_create_meeting,
    specivo_import_transcript,
    specivo_meeting_speakers,
    specivo_read_transcript,
)
from tests.integration.mcp_meeting_world import (
    call,
    content_lines,
    passage_count,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, build_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

SAMPLE = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts" / "speech_transcript.json"


def _transcript() -> str:
    document = json.loads(SAMPLE.read_text(encoding="utf-8"))
    document["segments"][0]["speaker"] = "S9"
    document["segments"][2]["speaker"] = "S9"
    return json.dumps(document, ensure_ascii=False)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSQ")


async def test_dry_run_lists_the_unlisted_id_then_it_is_mapped(world: World, db_session: AsyncSession) -> None:
    await call(
        world,
        "author",
        specivo_create_meeting,
        project_key=world.project.key,
        title="Release sync",
        starts_at="2026-12-03T10:00",
        timezone="Asia/Bangkok",
    )
    ref = "meeting:MSQ/1"

    report = await call(world, "author", specivo_import_transcript, ref=ref, content=_transcript())

    assert report.startswith("Dry run: nothing was stored.")
    assert "Format: speech-transcript. Passages: 4." in report
    assert 'Speaker labels: "Speaker S9" 2, "Speaker 2" 2' in report
    assert "unlisted_speaker 1" in report
    assert (
        '| $.segments[0].speaker: unlisted_speaker: The speaker id "S9" is not in "speakers": '
        '2 segments show as "Speaker S9"; map that label after the import.'
    ) in content_lines(report)
    assert await passage_count(db_session, world, 1) == 0

    imported = await call(world, "author", specivo_import_transcript, ref=ref, content=_transcript(), dry_run=False)
    assert imported.startswith("Imported 4 passages into meeting:MSQ/1")
    listed = await call(world, "author", specivo_meeting_speakers, ref=ref)
    assert re.search(r'^- #\d+ "Speaker S9" -> not mapped; 2 passages from p1$', listed, re.MULTILINE), listed

    mapped = await call(
        world,
        "author",
        specivo_meeting_speakers,
        ref=ref,
        op="map",
        label="Speaker S9",
        user=world.user("member").login,
    )
    assert '"Speaker S9" -> MSQ member' in mapped
    page = await call(world, "author", specivo_read_transcript, ref=ref)
    assert any(line.startswith("p1 [00:00:01 MSQ member]") for line in content_lines(page)), page
