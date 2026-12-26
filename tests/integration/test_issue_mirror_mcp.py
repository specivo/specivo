"""MCP answers that list a mirrored issue mark it as written by an outside user; other issues stay unmarked."""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import select

from specivo.mcp.mirror_lines import OUTSIDE_KEY, OUTSIDE_MARK
from specivo.models.issue import Issue
from tests.fixtures.forge_hooks import issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import connect, deliver, git_user

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# The shared fixtures.
mirror = support.mirror
queued = support.queued

_DUE = date(2026, 12, 28)


@pytest.fixture
async def mirrored(client, db_session, mirror, queued):
    """GHMIR-1 is mirrored (due on ``_DUE``); GHMIR-2 is a plain issue due the same day."""
    from specivo.schemas.issue import IssueCreate
    from specivo.services.issue_service import CreateChecks, IssueService

    integration = await connect(client, db_session, mirror)
    await deliver(client, db_session, mirror, integration, issues_payload(title="Widget gearbox squeaks"), queued)
    issue = (await db_session.execute(select(Issue).where(Issue.project_id == mirror.project.id))).scalar_one()
    issue.due_date = _DUE
    await IssueService().create(
        db_session,
        mirror.project,
        IssueCreate(
            project_key=mirror.project.key,
            tracker_id=mirror.tracker.id,
            subject="Gearbox plain note",
            due_date=_DUE,
        ),
        await git_user(db_session),
        checks=CreateChecks(privacy_permission=False, assignee=False, workflow=False),
        watch_author=False,
    )
    await db_session.commit()
    return mirror


def _line(text: str, needle: str) -> str:
    (line,) = [line for line in text.splitlines() if needle in line]
    return line


async def test_the_issue_list_marks_only_the_mirrored_issue(db_session, mirrored):
    from specivo.mcp.tools.issues import _list_issues

    text = await _list_issues(db_session, mirrored.manager, "GHMIR")
    assert OUTSIDE_MARK in _line(text, "GHMIR-1")
    assert OUTSIDE_MARK not in _line(text, "GHMIR-2")


async def test_the_notification_list_marks_the_mirrored_issue(db_session, mirrored):
    from specivo.mcp.tools.notifications import _notifications

    text = await _notifications(db_session, mirrored.alice, state="inbox")
    assert OUTSIDE_MARK in _line(text, "GHMIR-1")


@pytest.mark.parametrize("fmt", ["text", "json"])
async def test_the_agenda_marks_the_mirrored_issue(db_session, mirrored, fmt):
    from specivo.mcp.tools.agenda import _agenda

    out = await _agenda(db_session, mirrored.manager, "2026-12-27", "2026-12-29", "project:GHMIR", None, fmt)
    if fmt == "text":
        assert OUTSIDE_MARK in _line(out, "GHMIR-1")
        assert OUTSIDE_MARK not in _line(out, "GHMIR-2")
        return
    entries = {entry.get("ref"): entry for entry in json.loads(out)["items"]}
    assert entries["GHMIR-1"].get(OUTSIDE_KEY) is True
    assert OUTSIDE_KEY not in entries["GHMIR-2"]


async def test_keyword_search_marks_the_mirrored_issue(db_session, mirrored):
    from specivo.mcp.tools.search import _search

    text = await _search(db_session, mirrored.manager, "gearbox", project_key="GHMIR", scope="issues", mode="keyword")
    assert OUTSIDE_MARK in _line(text, "GHMIR-1")
    assert OUTSIDE_MARK not in _line(text, "GHMIR-2")


async def test_the_context_pack_marks_its_mirrored_subject(db_session, mirrored):
    from specivo.mcp.tools.context_pack import _context_pack

    plain = await _context_pack(db_session, mirrored.manager, "GHMIR-2", 2000)
    assert OUTSIDE_KEY not in plain
    pack = await _context_pack(db_session, mirrored.manager, "GHMIR-1", 2000)
    assert f'"{OUTSIDE_KEY}": true' in pack
