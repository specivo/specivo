"""MCP ``specivo_resolve_refs``: the ref check as an agent calls it, in the ``core`` toolset, read-only."""

from __future__ import annotations

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.register.links import specivo_resolve_refs
from specivo.mcp.toolsets import CORE, TOOLSETS
from specivo.models.meeting import MeetingParticipant
from specivo.services.meeting_conversation import sync_access
from specivo.testing.factories.meeting import PassageFactory, add_meeting
from tests.integration.mcp_meeting_world import call, refused, use_test_session  # noqa: F401
from tests.integration.meeting_world import World, add_issue, build_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "RFM")
    await add_issue(db_session, w, "open")
    await add_issue(db_session, w, "private", private_by="author")
    restricted = await add_meeting(
        db_session, project_id=w.project.id, number=1, author_id=w.user("author").id, visibility="participants"
    )
    db_session.add(PassageFactory.build(conversation_id=restricted.conversation_id, project_id=w.project.id, number=1))
    db_session.add(MeetingParticipant(meeting_id=restricted.id, user_id=w.user("agent").id))
    await db_session.flush()
    await sync_access(db_session, restricted)
    await db_session.commit()
    return w


def test_listed_in_core_as_read_only() -> None:
    assert "specivo_resolve_refs" in TOOLSETS[CORE]
    assert TOOL_ANNOTATIONS["specivo_resolve_refs"].read_only_hint is True


async def test_answers_json_per_ref(world: World) -> None:
    out = json.loads(
        await call(
            world,
            "author",
            specivo_resolve_refs,
            refs=["RFM-1", "RFM-2", "RFM-999", "meeting:RFM/1#p1", "RFM-1@2026-W48"],
            since="2020-01-01",
        )
    )
    assert out["since"].startswith("2020-01-01T00:00:00")
    refs = out["refs"]
    assert [r["visible"] for r in refs] == [True, True, False, True, False]
    assert refs[0]["url"] == "/issue/RFM-1/" and refs[0]["changed"] is True and "updated_at" in refs[0]
    assert refs[2] == {"ref": "RFM-999", "visible": False}
    assert refs[4] == {"ref": "RFM-1@2026-W48", "visible": False, "error": "unsupported_time"}


async def test_hidden_answers_like_missing_and_the_agent_follows_its_person(world: World) -> None:
    member = json.loads(await call(world, "member", specivo_resolve_refs, refs=["RFM-2", "RFM-998"]))["refs"]
    assert member == [{"ref": "RFM-2", "visible": False}, {"ref": "RFM-998", "visible": False}]
    agent = json.loads(
        await call(world, "agent", specivo_resolve_refs, refs=["meeting:RFM/1", "meeting:RFM/1#p1", "meeting:RFM/9"])
    )["refs"]
    assert [r["visible"] for r in agent] == [False, False, False]
    assert all(set(r) == {"ref", "visible"} for r in agent)


async def test_a_bad_since_is_refused(world: World) -> None:
    message = await refused(world, "author", specivo_resolve_refs, refs=["RFM-1"], since="last week")
    assert "since" in message
