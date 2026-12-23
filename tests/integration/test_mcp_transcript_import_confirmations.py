"""``specivo_import_transcript``: ``force_links`` and ``force_redactions`` confirm their own consequence each.

The consequences are simulated (a link check that always finds links, a
meeting that always has redactions); the REST tests use real links and
redactions. What is checked here is the tool's wiring: each flag reaches the
service on its own, a refusal names the flags it needs, and the tool's audit
row records both.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.services import transcript_service
from specivo.mcp.register.meetings import specivo_create_meeting, specivo_import_transcript
from tests.integration.mcp_meeting_world import (
    audit_rows,
    call,
    passage_count,
    plain_transcript,
    refused_fresh,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, build_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

REF = "meeting:MTC/1"


@pytest.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    w = await build_world(db_session, "MTC")
    await call(
        w,
        "author",
        specivo_create_meeting,
        project_key="MTC",
        title="Release sync",
        starts_at="2026-12-03T10:00",
        timezone="Asia/Bangkok",
    )
    await call(w, "author", specivo_import_transcript, ref=REF, content=plain_transcript(3), dry_run=False)

    async def found(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    monkeypatch.setattr(transcript_service, "_link_checks", [found])
    monkeypatch.setattr(transcript_service.transcript_redaction, "has_redactions", found)
    return w


async def _import(world: World, **flags: Any) -> str:
    return await call(
        world, "author", specivo_import_transcript, ref=REF, content=plain_transcript(2), dry_run=False, **flags
    )


@pytest.mark.parametrize(
    ("flags", "named", "not_named"),
    [
        ({}, ("force_redactions=true", "force_links=true"), ()),
        ({"force_links": True}, ("force_redactions=true",), ("force_links=true",)),
        ({"force_redactions": True}, ("force_links=true",), ("force_redactions=true",)),
    ],
    ids=["neither", "links-only", "redactions-only"],
)
async def test_a_refusal_names_the_flags_still_needed(
    db_session: AsyncSession, world: World, flags: dict, named: tuple, not_named: tuple
) -> None:
    message = await refused_fresh(
        db_session,
        world,
        "author",
        specivo_import_transcript,
        ref=REF,
        content=plain_transcript(2),
        dry_run=False,
        **flags,
    )
    for flag in named:
        assert flag in message, message
    for flag in not_named:
        assert flag not in message, message
    assert await passage_count(db_session, world, 1) == 3


async def test_both_flags_import_and_the_tool_audit_records_them(db_session: AsyncSession, world: World) -> None:
    out = await _import(world, force_links=True, force_redactions=True)

    assert "Imported 2 passages" in out and "replaced 3" in out
    assert await passage_count(db_session, world, 1) == 2
    rows = await audit_rows(db_session, world.user("author").id, "resource_access")
    imports = [r.details for r in rows if (r.details or {}).get("op") == "import" and r.details["dry_run"] is False]
    assert (imports[-1]["force_links"], imports[-1]["force_redactions"]) == (True, True)
    stored = await audit_rows(db_session, world.user("author").id, "meeting_transcript_imported")
    assert (stored[-1].details["force_links"], stored[-1].details["force_redactions"]) == (True, True)


async def test_an_append_needs_only_the_redactions_flag(db_session: AsyncSession, world: World) -> None:
    out = await call(
        world,
        "author",
        specivo_import_transcript,
        ref=REF,
        content=plain_transcript(2),
        mode="append",
        force_redactions=True,
        dry_run=False,
    )
    assert "Imported 2 passages" in out and "replaced 0" in out
    assert await passage_count(db_session, world, 1) == 5


async def test_a_dry_run_needs_no_flag(db_session: AsyncSession, world: World) -> None:
    out = await call(world, "author", specivo_import_transcript, ref=REF, content=plain_transcript(2))
    assert out.startswith("Dry run: nothing was stored.")
    assert await passage_count(db_session, world, 1) == 3
