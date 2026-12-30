"""Agent session steps leave out rows about a chat or meeting the reader may not open.

The reader the rule is about is a project manager who is no member of a
members-only chat. ``hidden_steps_clause`` filters when the rows are read, for
the session page, its REST twin, the figures and the evidence trail.
Positive controls: a member of the chat and an administrator keep the rows.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.api_audit import named_params
from specivo.models.meeting import Meeting
from specivo.models.project import ProjectKeyAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.agent_work_session_reads import hidden_steps_clause
from specivo.services.security_audit_service import AuditEvent, bounded_log
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.chat_world import build_chat_world, chat_row, create_chat
from tests.integration.meeting_world import World, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


class Talks:
    """A members-only and an open chat, a restricted and an open meeting; Manager is in neither closed one."""

    def __init__(self, db: AsyncSession, world: World) -> None:
        self.db, self.world = db, world
        self.closed_chat = self.open_chat = self.closed_meeting = self.open_meeting = 0

    async def meeting_id(self, number: int) -> int:
        found = await self.db.scalar(
            select(Meeting.id).where(Meeting.project_id == self.world.project.id, Meeting.number == number)
        )
        assert found is not None
        return found

    async def kept(self, rows: dict[str, dict], who: str) -> set[str]:
        """The names of the *rows* that *who* is shown."""
        logs = {
            name: bounded_log(
                {
                    "event_type": str(row.get("event", AuditEvent.RESOURCE_ACCESS)),
                    "project_id": self.world.project.id,
                    "resource_type": row.get("resource_type"),
                    "resource_id": row.get("resource_id"),
                    "details": {"source": "mcp", **row["details"]},
                }
            )
            for name, row in rows.items()
        }
        self.db.add_all(logs.values())
        await self.db.flush()
        ids = {log.id: name for name, log in logs.items()}
        stmt = select(SecurityAuditLog.id).where(SecurityAuditLog.id.in_(ids))
        clause = await hidden_steps_clause(self.db, self.world.user(who))
        if clause is not None:
            stmt = stmt.where(clause)
        return {ids[row_id] for row_id in (await self.db.execute(only_own_audit_rows(stmt))).scalars()}


@pytest_asyncio.fixture
async def talks(client: AsyncClient, db_session: AsyncSession) -> Talks:
    world = await build_chat_world(db_session, "AHC")
    out = Talks(db_session, world)
    out.closed_chat = (await create_chat(client, world, access="members", members=["member"]))["number"]
    out.open_chat = (await create_chat(client, world, access="project"))["number"]
    out.closed_meeting = (await create_meeting(client, world, visibility="participants"))["number"]
    out.open_meeting = (await create_meeting(client, world, visibility="project"))["number"]
    return out


def _params(**path_params: object) -> dict[str, object]:
    """What the API middleware stores of a request's path parameters."""
    return named_params({"type": "http", "path_params": path_params})


async def _shapes(talks: Talks, chat: int, meeting: int) -> dict[str, dict]:
    """Every way a writer names a chat or a meeting."""
    key = talks.world.project.key
    chat_id = (await chat_row(talks.db, talks.world, chat)).id
    route = "/api/v1/projects/{project_key}/"
    return {
        "chat_tool": {"details": {"tool": "read_conversation", "ref": f"chat:{key}/{chat}"}},
        "chat_anchor": {"details": {"tool": "link", "ref": f"{key}-1", "other_ref": f" Chat : {key.lower()}/{chat}#7"}},
        "chat_in_a_list": {"details": {"tool": "resolve_refs", "refs": [f"{key}-1", f"chat:{key}/{chat}"]}},
        "chat_event": {
            "event": AuditEvent.CONVERSATION_REQUEST_DISMISSED,
            "resource_type": "conversation",
            "resource_id": chat_id,
            "details": {"kind": "chat", "number": chat, "request_id": 5},
        },
        "chat_route": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "method": "PATCH",
                "route": f"{route}conversations/chat/{{number}}/",
                "params": _params(project_key=key.lower(), number=chat),
            },
        },
        "chat_part_route": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "method": "PATCH",
                "route": f"{route}conversations/chat/{{number}}/people/{{speaker_id}}/",
                "params": _params(project_key=key, number=chat, speaker_id="4"),
            },
        },
        "chat_in_a_query": {"details": {"tool": "search", "query": f"who wrote in chat:{key}/{chat}, and why"}},
        "meeting_after_a_line_break": {"details": {"tool": "who_knows", "ref": f"\nmeeting:{key}/{meeting}"}},
        "meeting_tool": {"details": {"tool": "show_meeting", "ref": f"meeting:{key}/{meeting}"}},
        "meeting_event": {
            "event": AuditEvent.MEETING_UPDATED,
            "resource_type": "meeting",
            "resource_id": await talks.meeting_id(meeting),
            "details": {"number": meeting},
        },
        "meeting_number": {
            "event": AuditEvent.MEETING_PROPOSAL_DECIDED,
            "resource_type": "meeting_proposal",
            "resource_id": 3,
            "details": {"number": meeting, "proposal_id": 3},
        },
        # The review of a passage link has only the link's id of its own; the route names the meeting.
        **{
            f"meeting_passage_link_{op}": {
                "event": AuditEvent.API_REQUEST,
                "details": {
                    "method": "POST",
                    "route": f"{route}meetings/{{number}}/passage-links/{{link_id}}/{op}/",
                    "params": _params(project_key=key, number=meeting, link_id="12"),
                },
            }
            for op in ("confirm", "reject")
        },
        "meeting_route": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "method": "PATCH",
                "route": f"{route}meetings/{{number}}/",
                "params": _params(project_key=key, number=meeting),
            },
        },
    }


async def test_a_manager_outside_a_chat_or_meeting_is_shown_no_row_that_names_it(talks: Talks) -> None:
    closed = await _shapes(talks, talks.closed_chat, talks.closed_meeting)
    assert await talks.kept(closed, "manager") == set()
    # Positive controls: its members, and an administrator.
    assert await talks.kept(closed, "author") == set(closed)
    assert await talks.kept(closed, "admin") == set(closed)
    # The member is in the chat, not in the meeting.
    assert await talks.kept(closed, "member") == {name for name in closed if name.startswith("chat")}


async def test_a_manager_is_shown_the_rows_of_an_open_chat_and_meeting(talks: Talks) -> None:
    shapes = await _shapes(talks, talks.open_chat, talks.open_meeting)
    assert await talks.kept(shapes, "manager") == set(shapes)
    # No view_conversations and no view_meetings.
    assert await talks.kept(shapes, "issues_only") == set()


async def test_one_hidden_ref_among_open_ones_hides_the_row(talks: Talks) -> None:
    key = talks.world.project.key
    refs = [f"chat:{key}/{talks.open_chat}", f"chat:{key}/{talks.closed_chat}"]
    rows = {"mixed": {"details": {"tool": "resolve_refs", "refs": refs}}}
    assert await talks.kept(rows, "manager") == set()
    assert await talks.kept(rows, "member") == {"mixed"}


async def test_each_ref_of_a_text_is_looked_up_in_its_own_project(talks: Talks, client: AsyncClient) -> None:
    """A text naming an open chat and an open meeting stays, though neither number is open in the other's place."""
    key = talks.world.project.key
    text = f"compare chat:{key}/{talks.open_chat} with meeting:{key}/{talks.open_meeting}"
    rows = {
        "both_open": {"details": {"tool": "search", "query": text}},
        "one_closed": {"details": {"tool": "search", "query": f"{text} and chat:{key}/{talks.closed_chat}"}},
        "after_a_broken_ref": {
            "details": {"tool": "search", "query": f"chat:{key}/latest and meeting:{key}/{talks.closed_meeting}"}
        },
        "no_such_project": {"details": {"tool": "search", "query": f"{text} and chat:NOSUCH/{talks.open_chat}"}},
    }
    assert await talks.kept(rows, "manager") == {"both_open"}
    assert await talks.kept(rows, "member") == {"both_open", "one_closed"}


async def test_a_number_is_looked_up_among_what_the_row_is_about(talks: Talks, client: AsyncClient) -> None:
    """Chat 2 is open and meeting 2 is not: a row about meeting 2 is not taken for one about the chat."""
    number = (await create_chat(client, talks.world, access="project"))["number"]
    meeting = 0
    while meeting < number:
        meeting = (await create_meeting(client, talks.world, visibility="participants"))["number"]
    assert meeting == number
    rows = {
        "hold": {
            "event": AuditEvent.CONVERSATION_LEGAL_HOLD_SET,
            "resource_type": "conversation",
            "resource_id": (await chat_row(talks.db, talks.world, number)).id,
            "details": {"kind": "meeting", "number": number},
        },
        "tool": {"details": {"tool": "show_meeting", "number": number}},
        "transcript": {"details": {"tool": "read_transcript", "number": number}},
        "chat": {"event": AuditEvent.CONVERSATION_UPDATED, "details": {"kind": "chat", "number": number}},
    }
    assert await talks.kept(rows, "manager") == {"chat"}
    assert await talks.kept(rows, "author") == set(rows)


async def test_rows_that_name_no_chat_stay_and_those_that_lead_nowhere_go(talks: Talks) -> None:
    key = talks.world.project.key
    stay = {
        "list": {"details": {"tool": "list_conversations", "project_key": key, "op": "list"}},
        "report": {"details": {"tool": "conversation_report", "project_key": key}},
        "list_route": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "method": "GET",
                "route": "/api/v1/projects/{project_key}/conversations/",
                "params": _params(project_key=key),
            },
        },
        "address": {"details": {"tool": "search", "query": "notes of the meeting: https://example.org/2026/12"}},
        "words": {"details": {"tool": "search", "query": "chat: and/or 3 people"}},
        "issue": {"details": {"tool": "show_issue", "query": "Meeting: chat about 12/3", "number": 4}},
    }
    go = {
        "deleted_chat": {"details": {"tool": "read_conversation", "ref": f"chat:{key}/999"}},
        "unknown_project": {"details": {"tool": "read_conversation", "ref": "chat:NOSUCHPROJECT/1"}},
        "source": {
            "event": AuditEvent.CONVERSATION_INGEST_REFUSED,
            "resource_type": "conversation_source",
            "resource_id": 1,
            "details": {"source_id": 1, "code": "chat_not_connected"},
        },
        "series_tool": {"details": {"tool": "series_speakers", "series_id": 1, "op": "list"}},
        "other_parameter": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "route": "/api/v1/conversation-sources/{source_id}/chats/{external_chat_id}",
                "params": {"source_id": "1", "external_chat_id": "-100200"},
            },
        },
        # A row written before the number was stored.
        "old_route": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "method": "PUT",
                "route": "/api/v1/projects/{project_key}/conversations/chat/{number}/members/",
                "params": {"project_key": key},
            },
        },
        "created_by_route": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "method": "POST",
                "route": "/api/v1/projects/{project_key}/meetings/",
                "params": _params(project_key=key),
            },
        },
        "odd_params": {
            "event": AuditEvent.API_REQUEST,
            "details": {"method": "PUT", "route": "/api/v1/projects/{project_key}/meetings/{number}/", "params": [1]},
        },
        "odd_number": {
            "event": AuditEvent.API_REQUEST,
            "details": {
                "route": "/api/v1/projects/{project_key}/meetings/{number}/",
                "params": {"project_key": key, "number": "1 OR 1=1"},
            },
        },
    }
    assert await talks.kept({**stay, **go}, "manager") == set(stay)
    assert await talks.kept({**stay, **go}, "admin") == {*stay, *go}


async def test_a_renamed_project_keeps_the_rows_of_its_closed_chat_hidden(talks: Talks) -> None:
    project = talks.world.project
    old = project.key
    rows = {
        "closed": {"details": {"tool": "read_conversation", "ref": f"chat:{old}/{talks.closed_chat}"}},
        "open": {"details": {"tool": "read_conversation", "ref": f"chat:{old}/{talks.open_chat}"}},
    }
    project.key = "AHCNEW"
    talks.db.add(ProjectKeyAlias(old_key=old, project_id=project.id, renamed_by_id=talks.world.user("admin").id))
    await talks.db.flush()
    assert await talks.kept(rows, "manager") == {"open"}
    assert await talks.kept(rows, "member") == {"closed", "open"}
