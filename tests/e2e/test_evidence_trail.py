"""E2E: "How this was written" under an agent's comment opens the steps its session made before it.

The world, the agent session's audit rows and the agent's comment are written
straight into the database (the browser suite has no agent), at fixed times
before the comment. Checked at the desktop and the phone viewport (ADR-0005).
"""

from __future__ import annotations

import asyncio
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def _seed(prefix: str) -> str:
    """The world, three steps of the agent's session and its comment on issue 1; the issue's key."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from specivo.core.utils import utcnow
    from specivo.models.journal import Journal
    from specivo.models.security_audit import SecurityAuditLog
    from tests.integration.decision_world import build_world

    async def _run() -> str:
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                w = await build_world(db, prefix)
                agent = w.user("agent_for_recorder")
                # A session id of its own per seed: the E2E database keeps the rows of earlier tests.
                session = 7_000_000 + secrets.randbelow(1_000_000)
                written = utcnow() - timedelta(minutes=1)
                steps = [
                    ("search_query", {"tool": "search", "query": "database choice", "mode": "keyword"}, 4),
                    ("issue_read", {"tool": "show_issue", "issue_ref": w.ref("open")}, 3),
                    ("wiki_read", {"tool": "read_wiki", "project_key": prefix, "slug": "design-notes"}, 2),
                ]
                for event_type, details, minutes in steps:
                    db.add(
                        SecurityAuditLog(
                            event_type=event_type,
                            user_id=agent.id,
                            agent_session_id=session,
                            project_id=w.project.id,
                            details={"source": "mcp", "result_count": 1, **details},
                            created_at=written - timedelta(minutes=minutes),
                        )
                    )
                db.add(
                    Journal(
                        issue_id=w.issues["open"].id,
                        project_id=w.project.id,
                        user_id=agent.id,
                        on_behalf_of_id=w.user("recorder").id,
                        agent_session_id=session,
                        notes="Chose PostgreSQL after reading the design notes.",
                        sequence=3,
                        created_at=written,
                    )
                )
                await db.commit()
                return w.ref("open")
        finally:
            await engine.dispose()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


@pytest.fixture
def issue_key(e2e_server: str) -> str:
    return _seed(unique_key("EVT"))


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 900}, {"width": 375, "height": 812}])
def test_how_this_was_written_lists_the_steps(admin_page: Page, issue_key: str, viewport: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.set_viewport_size(viewport)
    admin_page.goto(f"/issue/{issue_key}/")
    links = admin_page.get_by_test_id("evidence-trail-link")
    expect(links).to_have_count(1)
    links.get_by_text("How this was written").click()
    trail = admin_page.get_by_test_id("evidence-trail")
    expect(trail).to_be_visible()
    steps = trail.locator(".sp-evidence-trail-step")
    expect(steps).to_have_count(3)
    expect(steps.nth(0)).to_contain_text("wiki:")
    expect(steps.nth(1)).to_contain_text(issue_key)
    expect(steps.nth(2)).to_contain_text("database choice")
    assert admin_page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2")
    tracker.assert_no_errors()
