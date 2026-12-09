"""E2E: the glossary pages, in a project with no AI provider.

- A curator creates a concept, adds two aliases with the keyboard only, sees the
  dry-run count of each before saving it, and opens an issue that mentions the
  concept from its mentions list.
- Rejecting a mention removes it, also after a reload.
- An extracted concept (written straight to the database, the way an extraction
  run stores it: the browser suite has no model and no Celery worker) is promoted,
  or merged into a curated concept, without a page reload.

Matching normally runs in a Celery task after the glossary changes. The suite has
no worker, so :func:`_rematch` runs the same matching once in a subprocess.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import textwrap
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.glossary_page import ConceptPage, GlossaryList, NewConceptForm

pytestmark = [pytest.mark.e2e]


def _db_value(sql: str, *args: object) -> object:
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


def _rematch(project_id: int) -> None:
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


@pytest.fixture
def project(api_client: httpx.Client) -> dict:
    """A project with three issues that name single sign-on in different ways, and no AI provider."""
    created = create_project(api_client, prefix="GLO")
    key = created["key"]
    created["issues"] = {
        "sso": create_issue(api_client, key, "Enable SSO for the admin panel"),
        "mobile": create_issue(api_client, key, "SSO login fails on mobile"),
        "oidc": create_issue(api_client, key, "Document the OIDC login flow"),
    }
    return created


def _curated(api_client: httpx.Client, key: str, name: str, aliases: list[str]) -> dict:
    resp = api_client.post(f"/api/v1/projects/{key}/glossary/", json={"name": name, "aliases": aliases})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _extracted(project: dict, name: str, issue: str) -> int:
    """An extracted concept with its primary term and one model mention, and the extraction switched on."""
    _db_value(
        "UPDATE projects SET settings = coalesce(settings, '{}'::jsonb) || '{\"concept_extraction\": true}'::jsonb"
        " WHERE id = $1 RETURNING id",
        project["id"],
    )
    normalized = name.lower()
    concept_id = int(
        _db_value(
            "INSERT INTO entity_concepts (project_id, name, normalized, kind) VALUES ($1, $2, $3, 'feature') "
            "RETURNING id",
            project["id"],
            name,
            normalized,
        )
    )
    _db_value(
        "INSERT INTO concept_terms (concept_id, project_id, term, normalized, is_primary, match_case)"
        " VALUES ($1, $2, $3, $4, true, false) RETURNING id",
        concept_id,
        project["id"],
        name,
        normalized,
    )
    _db_value(
        "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end, confidence, origin,"
        " origin_detail, created_autonomous) VALUES ($1, $2, $3, 0, 5, 0.9, 'llm', 'small-model', true) RETURNING id",
        concept_id,
        project["issues"][issue]["id"],
        name,
    )
    return concept_id


def test_create_a_concept_add_aliases_with_their_counts_and_open_a_mention(admin_page: Page, project: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = project["key"]
    glossary = GlossaryList(admin_page)
    glossary.open(key)
    expect(glossary.empty).to_contain_text("no AI model is needed")
    glossary.new.click()

    form = NewConceptForm(admin_page)
    expect(form.form).to_be_visible()
    form.name.fill("Single sign-on")
    form.kind.select_option("feature")
    form.create.click()

    concept = ConceptPage(admin_page)
    expect(concept.title).to_have_text("Single sign-on")
    concept.wait_ready()

    # First alias: the count shows while typing, before anything is saved; Enter saves it.
    concept.type_alias("SSO")
    expect(concept.alias_count).to_contain_text("would match 2 issues and 0 wiki pages")
    assert concept.term("SSO").count() == 0
    admin_page.keyboard.press("Enter")
    expect(concept.term("SSO")).to_be_visible()
    expect(concept.alias_input).to_be_focused()

    # Second alias, keyboard only again: its own count before saving it.
    concept.type_alias("OIDC login")
    expect(concept.alias_count).to_contain_text("would match 1 issue and 0 wiki pages")
    assert concept.term("OIDC login").count() == 0
    admin_page.keyboard.press("Tab")
    expect(concept.alias_match_case).to_be_focused()
    admin_page.keyboard.press("Tab")
    admin_page.keyboard.press("Enter")
    expect(concept.term("OIDC login")).to_be_visible()

    _rematch(project["id"])
    admin_page.reload()
    expect(concept.mention_total).to_have_text("3")
    expect(concept.mentions).to_have_count(3)
    link = concept.mention("SSO login fails on mobile").get_by_test_id("glossary-mention-link")
    link.click()
    admin_page.wait_for_url(f"**/issue/{project['issues']['mobile']['key']}/**")

    glossary.open(key)
    expect(glossary.row("Single sign-on").get_by_test_id("glossary-mention-count")).to_contain_text("3 mentions")
    tracker.assert_no_errors()


def test_rejecting_a_mention_removes_it_for_good(admin_page: Page, api_client: httpx.Client, project: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    sso = _curated(api_client, project["key"], "Single sign-on", ["SSO"])
    _rematch(project["id"])
    concept = ConceptPage(admin_page)
    concept.open(project["key"], sso["id"])
    expect(concept.mentions).to_have_count(2)
    concept.mark_no_reload()

    concept.mention("SSO login fails on mobile").get_by_test_id("glossary-mention-reject").click()
    expect(admin_page.get_by_test_id("glossary-mentions-done")).to_be_visible()
    expect(concept.mentions).to_have_count(1)
    expect(concept.mention_total).to_have_text("1")
    assert not concept.reloaded()

    admin_page.reload()
    expect(concept.mentions).to_have_count(1)
    expect(concept.mention("SSO login fails on mobile")).to_have_count(0)
    tracker.assert_no_errors()


def test_merge_an_extracted_concept_without_a_reload(admin_page: Page, api_client: httpx.Client, project: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = project["key"]
    target = _curated(api_client, key, "Single sign-on", ["SSO"])
    duplicate = _extracted(project, "Sign-on portal", "oidc")

    concept = ConceptPage(admin_page)
    concept.open(key, duplicate)
    concept.wait_ready()
    expect(concept.extracted).to_be_visible()
    concept.mark_no_reload()

    concept.merge_input.focus()
    admin_page.keyboard.type("Single", delay=20)
    option = admin_page.get_by_role("option", name="Single sign-on")
    expect(option).to_be_visible()
    admin_page.keyboard.press("ArrowDown")
    admin_page.keyboard.press("Enter")
    expect(concept.merge_confirm).to_contain_text("Merge “Sign-on portal” into “Single sign-on”?")
    concept.merge_submit.click()

    expect(concept.done).to_contain_text("Merged “Sign-on portal” into “Single sign-on”")
    expect(concept.title).to_have_text("Single sign-on")
    expect(concept.term("Sign-on portal")).to_be_visible()
    admin_page.wait_for_url(f"**/projects/{key}/glossary/{target['id']}/")
    assert not concept.reloaded()

    glossary = GlossaryList(admin_page)
    glossary.open(key, "extracted=1")
    expect(glossary.row("Single sign-on")).to_be_visible()
    expect(glossary.row("Sign-on portal")).to_have_count(0)
    tracker.assert_no_errors()


def test_promote_an_extracted_concept_without_a_reload(admin_page: Page, project: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    found = _extracted(project, "Release train", "sso")
    concept = ConceptPage(admin_page)
    concept.open(project["key"], found)
    concept.mark_no_reload()
    concept.promote.click()
    expect(concept.done).to_contain_text("Promoted")
    expect(concept.extracted).to_have_count(0)
    expect(concept.alias_input).to_be_visible()
    assert not concept.reloaded()
    tracker.assert_no_errors()


def test_a_viewer_sees_no_edit_control(auth_page: Page, api_client: httpx.Client, project: dict) -> None:
    sso = _curated(api_client, project["key"], "Single sign-on", ["SSO"])
    role_id = _db_value(
        "INSERT INTO roles (name, permissions, issues_visibility) VALUES ($1, '[\"view_issues\"]'::jsonb, 'all') "
        "RETURNING id",
        f"Reader {project['key']}",
    )
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", "e2e_user")
    resp = api_client.post(
        f"/api/v1/projects/{project['key']}/members/", json={"user_id": user_id, "role_ids": [role_id]}
    )
    assert resp.status_code in (200, 201), resp.text
    concept = ConceptPage(auth_page)
    concept.open(project["key"], sso["id"])
    expect(concept.term("SSO")).to_be_visible()
    expect(concept.alias_input).to_have_count(0)
    expect(auth_page.get_by_test_id("glossary-alias-remove")).to_have_count(0)
    expect(auth_page.get_by_test_id("glossary-archive")).to_have_count(0)
