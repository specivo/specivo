"""Shared E2E test helpers — console error tracking and common UI assertions.

Every page-centric test file should use ConsoleErrorTracker in its first test
to catch JS errors (e.g. wrong Alpine.js build, broken inline scripts).

Shared component assertions (header search, avatar popup, sidebar) are tested
from each page file without duplicating assertion logic.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from playwright.sync_api import Locator, Page, expect

# Console messages that are not real errors (browser extensions, dev tooling)
CONSOLE_ALLOWLIST: list[str] = [
    "Download the React DevTools",
    "Manifest:",
    "[HMR]",
    "favicon",
]


@dataclass
class ConsoleErrorTracker:
    """Collects JS console errors and uncaught exceptions during a test.

    Usage::

        tracker = ConsoleErrorTracker().attach(page)
        page.goto("/some-page/")
        page.wait_for_load_state("networkidle")
        tracker.assert_no_errors()
    """

    errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)

    def _on_console(self, msg) -> None:
        if msg.type == "error":
            text = msg.text
            if not any(pattern in text for pattern in CONSOLE_ALLOWLIST):
                self.errors.append(text)

    def _on_pageerror(self, error) -> None:
        self.page_errors.append(str(error))

    def attach(self, page: Page) -> ConsoleErrorTracker:
        """Start listening for console errors on *page*."""
        page.on("console", self._on_console)
        page.on("pageerror", self._on_pageerror)
        return self

    def assert_no_errors(self) -> None:
        """Fail the test if any JS errors were collected."""
        all_errors = self.errors + self.page_errors
        assert not all_errors, "JS console errors detected:\n" + "\n".join(f"  - {e}" for e in all_errors)


# ---------------------------------------------------------------------------
# Shared component assertions
# ---------------------------------------------------------------------------


def assert_header_search(page: Page) -> None:
    """Verify the global search field is visible in the header."""
    expect(page.locator("#global-search")).to_be_visible()


def assert_avatar_popup(page: Page) -> None:
    """Open avatar dropdown and verify Profile / Preferences / API Keys / Sign out."""
    trigger = page.locator(".header-user")
    trigger.click()
    dropdown = page.locator(".user-dropdown")
    expect(dropdown).to_be_visible()
    expect(dropdown.locator("a[href='/my/profile/']")).to_be_visible()
    expect(dropdown.locator("a[href='/my/preferences/']")).to_be_visible()
    expect(dropdown.locator("a[href='/my/api-keys/']")).to_be_visible()
    expect(dropdown.locator("form[action='/logout/'] button[type='submit']")).to_be_visible()
    # Close dropdown by pressing Escape
    page.keyboard.press("Escape")


def assert_global_sidebar(page: Page, *, is_admin: bool = False) -> None:
    """Verify global sidebar items: Search, Dashboard, Projects (+ Admin)."""
    sidebar = page.locator("nav.sidebar")
    expect(sidebar.locator("a[href='/search/']")).to_be_visible()
    expect(sidebar.locator("a.sidebar-item[href='/']")).to_be_visible()
    expect(sidebar.locator("a[href='/projects/']")).to_be_visible()
    if is_admin:
        expect(sidebar.locator("a[href='/admin/']")).to_be_visible()


def assert_project_sidebar(page: Page, project_key: str) -> None:
    """Verify project sidebar items when inside a project context."""
    sidebar = page.locator("nav.sidebar")
    base = f"/projects/{project_key}"
    expect(sidebar.locator(f"a[href='{base}/issues/']")).to_be_visible()
    expect(sidebar.locator(f"a[href='{base}/backlog/']")).to_be_visible()
    expect(sidebar.locator(f"a[href='{base}/wiki/']")).to_be_visible()
    expect(sidebar.locator(f"a[href='{base}/roadmap/']")).to_be_visible()
    expect(sidebar.locator(f"a[href='{base}/time-entries/']")).to_be_visible()
    expect(sidebar.locator(f"a[href='{base}/sprints/']")).to_be_visible()
    expect(sidebar.locator(f"a[href='{base}/settings/']")).to_be_visible()


def rematch_project(project_id: int) -> None:
    """Match the project's issues and pages against its glossary, as the Celery task does."""
    script = textwrap.dedent(
        f"""
        import asyncio
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from specivo.core.config import get_settings
        from specivo.services.glossary_rematch import rematch_project

        async def main():
            engine = create_async_engine(get_settings().database_url)
            try:
                async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                    await rematch_project(session, {int(project_id)})
            finally:
                await engine.dispose()

        asyncio.run(main())
        """
    )
    result = subprocess.run(
        ["uv", "run", "python", "-c", script],
        env={**os.environ},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def role_id(api: httpx.Client, name: str) -> int:
    """The id of the role called *name*, searched on every page of the admin role list.

    Tests that insert roles straight into the table leave them at the default
    position, ahead of the seeded ones, so after a full run a seeded role such
    as Developer is no longer on the first page.
    """
    offset = 0
    while True:
        resp = api.get("/api/v1/admin/roles/", params={"limit": 200, "offset": offset})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        for role in body["items"]:
            if role["name"] == name:
                return int(role["id"])
        offset += len(body["items"])
        assert body["items"] and offset < body["total_count"], f"no role named {name!r}"


def settle_after(page: Page, target_id: str, action: Callable[[], object]) -> None:
    """Run ``action`` (a click that loads a block with htmx) and wait until the block settles.

    htmx wires up swapped-in forms only when the swap settles, a moment after
    the content shows; a key pressed in between can reach a form htmx has not
    taken over yet.
    """
    page.evaluate(
        "(id) => { window.__spSettled = false;"
        " document.body.addEventListener('htmx:afterSettle', (e) => {"
        " if (e.detail.target && e.detail.target.id === id) window.__spSettled = true; }); }",
        target_id,
    )
    action()
    page.wait_for_function("window.__spSettled === true")


def open_relations_tab(page: Page, ref: str) -> Locator:
    """Open an issue's Relations tab, wait for it to settle and return the ``#issue-mentions`` block."""
    page.goto(f"/issue/{ref}/")
    settle_after(page, "issue-mentions", page.locator(".activity-tab", has_text="Relations").click)
    return page.locator("#issue-mentions")


def db_value(sql: str, *args: object) -> object:
    """Run one SQL statement against the E2E database and return the first column of its first row."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    import asyncpg

    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> object:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()
