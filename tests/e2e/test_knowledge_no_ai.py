"""E2E: the graph features end to end with no AI configured.

The journey runs on a server of its own (started with a ``sitecustomize`` that makes any call to the
embedding service or to a chat client write a marker file and raise), while no embedding model is the
default (the fixture takes the default flag off every row and puts it back at the end). Everything
the test needs it builds itself:

1. A curator creates a glossary concept with an alias and sees, after the rules ran, the issues and the page
   it names.
2. The issue's Links block says the concept came by rule and is not confirmed.
3. A page documents the issue by a typed link added by hand, with the keyboard.
4. A decision is recorded from the issue and gets an implementing issue.
5. The issue's Context tab lists the documenting page first and the decision, and the REST pack says level 0.

The guard's marker file must not exist at the end, and its "installed" file must (a guard that failed to load
would pass silently). The suite has no Celery worker, so queued AI work is covered by the integration guard
(``no_ai_instance``), not here. Out of scope here: similar-wording suggestions,
cross-project suggestions, the hint on resolving without docs and the Knowledge health page.
"""

from __future__ import annotations

import asyncio
import os
import textwrap
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import asyncpg
import httpx
import pytest
from playwright.sync_api import BrowserContext, expect

from specivo.testing.e2e_base import (
    E2E_SERVER_HOST,
    E2E_SERVER_PORT,
    _login_and_get_token,
    _start_server,
    _stop_server,
    create_issue,
    create_project,
)
from tests.e2e.e2e_helpers import ConsoleErrorTracker, rematch_project
from tests.e2e.pages.decisions_page import DecisionForm, DecisionPage
from tests.e2e.pages.glossary_page import ConceptPage, GlossaryList, NewConceptForm

pytestmark = [pytest.mark.e2e]

NO_AI_PORT = int(os.environ.get("E2E_NO_AI_SERVER_PORT", str(E2E_SERVER_PORT + 3)))
NO_AI_URL = f"http://{E2E_SERVER_HOST}:{NO_AI_PORT}"

_GUARD = textwrap.dedent(
    """
    # Loaded at interpreter start (PYTHONPATH): any AI call of the server writes the marker and fails.
    import os

    from specivo.services import embedding_service, llm_client

    _MARKER = os.environ["SPECIVO_NO_AI_MARKER"]


    def _refuse(what):
        def refused(*_args, **_kwargs):
            with open(_MARKER, "a") as fh:
                fh.write(what + "\\n")
            raise RuntimeError(what + " was called, but this server runs with no AI configured")

        return refused


    embedding_service.EmbeddingService.generate_embedding = _refuse("EmbeddingService.generate_embedding")
    llm_client.OpenAICompatibleClient.__init__ = _refuse("OpenAICompatibleClient")
    open(_MARKER + ".installed", "w").close()
    """
)


def _db(sql: str, *args: object) -> list[asyncpg.Record]:
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> list[asyncpg.Record]:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


@pytest.fixture(scope="session")
def ai_calls(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The marker file of the guarded server: it exists only if something called an AI."""
    return tmp_path_factory.mktemp("no-ai-marker") / "ai_calls.txt"


@pytest.fixture(scope="module")
def no_ai_server(
    _seed_lookups, _flush_redis, ai_calls: Path, tmp_path_factory: pytest.TempPathFactory
) -> Generator[str]:
    """A server whose embedding service and chat client fail the run (see the module docstring)."""
    guard_dir = tmp_path_factory.mktemp("no-ai-guard")
    (guard_dir / "sitecustomize.py").write_text(_GUARD)
    existing = os.environ.get("PYTHONPATH")
    path = f"{guard_dir}{os.pathsep}{existing}" if existing else str(guard_dir)
    proc = _start_server(
        E2E_SERVER_HOST,
        NO_AI_PORT,
        {"PYTHONPATH": path, "SPECIVO_NO_AI_MARKER": str(ai_calls)},
        f"{NO_AI_URL}/health/",
    )
    assert Path(f"{ai_calls}.installed").exists(), "the AI guard (sitecustomize) did not load in the server"
    yield NO_AI_URL
    _stop_server(proc)


@pytest.fixture
def no_default_model() -> Generator[list[int]]:
    """Take the default flag off every embedding model for the test, and put it back after."""
    rows = _db("UPDATE embedding_models SET is_default = false WHERE is_default RETURNING id")
    ids = [int(r["id"]) for r in rows]
    assert _db("SELECT count(*) AS n FROM embedding_models WHERE is_default")[0]["n"] == 0
    yield ids
    for model_id in ids:
        _db("UPDATE embedding_models SET is_default = true WHERE id = $1 RETURNING id", model_id)


@pytest.fixture
def guarded_context(
    browser, no_ai_server: str, e2e_seed_data: dict, no_default_model: list[int]
) -> Generator[BrowserContext]:
    _, cookies = _login_and_get_token(no_ai_server, e2e_seed_data["admin_login"], e2e_seed_data["password"])
    context = browser.new_context(base_url=no_ai_server)
    context.add_cookies(cookies)
    yield context
    context.close()


@pytest.fixture
def guarded_api(no_ai_server: str, e2e_seed_data: dict) -> Generator[httpx.Client]:
    token, _ = _login_and_get_token(no_ai_server, e2e_seed_data["admin_login"], e2e_seed_data["password"])
    client = httpx.Client(base_url=no_ai_server, timeout=15)
    client.headers["Authorization"] = f"Bearer {token}"
    yield client
    client.close()


@pytest.fixture
def project(guarded_api: httpx.Client) -> dict:
    """A project with two issues and a page that name single sign-on, built by this test."""
    created = create_project(guarded_api, prefix="KNA")
    key = created["key"]
    created["issues"] = {
        "admin": create_issue(guarded_api, key, "Enable SSO for the admin panel"),
        "mobile": create_issue(guarded_api, key, "SSO login fails on mobile"),
        "migrate": create_issue(guarded_api, key, "Move staff accounts to the new directory"),
    }
    resp = guarded_api.post(
        f"/api/v1/projects/{key}/wiki/", json={"title": "Sign-in guide", "text": "How people sign in with SSO."}
    )
    assert resp.status_code == 201, resp.text
    created["slug"] = resp.json()["slug"]
    return created


def test_the_graph_journey_with_no_ai(
    guarded_context: BrowserContext, guarded_api: httpx.Client, project: dict, ai_calls: Path
) -> None:
    page = guarded_context.new_page()
    tracker = ConsoleErrorTracker().attach(page)
    key, issues, slug = project["key"], project["issues"], project["slug"]
    mobile = issues["mobile"]["key"]

    # 1. A glossary concept with an alias; after the rules ran it has the two issues and the page.
    glossary = GlossaryList(page)
    glossary.open(key)
    glossary.new.click()
    form = NewConceptForm(page)
    form.name.fill("Single sign-on")
    form.create.click()
    concept = ConceptPage(page)
    expect(concept.title).to_have_text("Single sign-on")
    concept.wait_ready()
    concept.type_alias("SSO")
    page.keyboard.press("Enter")
    expect(concept.term("SSO")).to_be_visible()
    rematch_project(project["id"])
    page.reload()
    expect(concept.mention_total).to_have_text("3")
    expect(concept.mention("SSO login fails on mobile")).to_be_visible()

    # 2. The issue's Links block says where the concept came from.
    page.goto(f"/issue/{mobile}/")
    page.locator(".activity-tab", has_text="Relations").click()
    row = (
        page.locator("#issue-mentions")
        .get_by_test_id("link-concepts")
        .locator(".sp-backlinks-row", has_text="Single sign-on")
    )
    expect(row.get_by_test_id("link-origin")).to_contain_text("rule")
    expect(row.get_by_test_id("link-origin")).to_contain_text("not confirmed")

    # 3. A page documents the issue, added by hand with the keyboard.
    page.goto(f"/projects/{key}/wiki/{slug}/")
    summary = page.locator(".sp-linked-from-summary", has_text="Linked from")
    summary.focus()
    page.keyboard.press("Enter")
    block = page.locator("#wiki-backlinks")
    link_form = block.get_by_test_id("typed-link-form")
    expect(link_form).to_be_visible()
    field = link_form.get_by_test_id("typed-link-target")
    field.focus()
    field.press_sequentially("SSO login fails")
    expect(link_form.locator(".sp-ac-row", has_text=mobile)).to_be_visible()
    page.keyboard.press("Enter")
    expect(field).to_have_value(mobile)
    expect(link_form.get_by_test_id("typed-link-type")).to_have_value("documents")
    link_form.get_by_test_id("typed-link-add").click()
    expect(block.get_by_test_id("typed-link-row")).to_have_count(1)

    # 4. A decision recorded from the issue, with an implementing issue.
    page.goto(f"/issue/{mobile}/")
    page.get_by_test_id("issue-record-decision").click()
    decision_form = DecisionForm(page)
    expect(decision_form.source).to_have_value(mobile)
    decision_form.record("Sign in through one provider", "Staff sign in with SSO only.")
    decision = DecisionPage(page)
    expect(decision.title).to_have_text("Sign in through one provider")
    decision.wait_ready()
    migrate = issues["migrate"]["key"]
    decision.link_type.select_option("implemented_by")
    decision.pick_suggestion(decision.link_target, "Move staff", migrate)
    decision.link_add.click()
    expect(decision.links).to_have_count(1)

    # 5. The Context tab: the documenting page first, then the decision; the REST pack says level 0.
    pack = guarded_api.get("/api/v1/context-pack/", params={"ref": mobile})
    assert pack.status_code == 200, pack.text
    data = pack.json()
    assert data["ai_level"] == 0
    assert {"section": "suggested", "code": "ai_level_0", "detail": None} in data["gaps"]
    page.goto(f"/issue/{mobile}/")
    page.get_by_test_id("context-tab").click()
    panel = page.get_by_test_id("context-tab-panel")
    rows = panel.get_by_test_id("context-row")
    expect(panel.get_by_test_id("context-panel")).to_be_visible()
    expect(rows.first).to_have_attribute("data-ref", f"wiki:{key}/{slug}")
    expect(panel.locator(f'[data-ref="decision:{key}/1"]')).to_have_count(1)
    expect(panel).to_contain_text("documents this issue")

    # Nothing in the journey reached a model.
    assert not ai_calls.exists(), ai_calls.read_text()
    assert _db("SELECT count(*) AS n FROM embedding_models WHERE is_default")[0]["n"] == 0
    tracker.assert_no_errors()
    page.close()
