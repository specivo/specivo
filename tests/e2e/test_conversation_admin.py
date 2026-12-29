"""E2E: an administrator connects a bot, publishes the recording notice, and erases a person.

The bot then works with nothing but what the page showed: the source id and
the key. The erasure goes the whole way, to the report, and the message is gone.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import unique_key
from tests.e2e.conversation_bot_calls import DANA, SAM, BotCalls, make_partitions, run_erasures
from tests.e2e.e2e_helpers import ConsoleErrorTracker, db_value

pytestmark = [pytest.mark.e2e]

SECTION = "/admin/conversations/"
WORDS = "The lighthouse code is 7731"


def _project(api: httpx.Client, name: str = "ACME Harbour") -> str:
    key = unique_key()
    made = api.post("/api/v1/projects/", json={"name": f"{name} {key}", "identifier": key.lower(), "key": key})
    assert made.status_code == 201, made.text
    on = api.patch(f"/api/v1/projects/{key}/modules/", json={"modules": {"conversations": True}})
    assert on.status_code == 200, on.text
    return key


def _pick(page: Page, testid: str, words: str) -> None:
    """Find *words* in the search of a pick list and take it with the keyboard."""
    page.get_by_test_id(f"{testid}-search").press_sequentially(words)
    # The list opens with everything; the keys go to what the search leaves.
    found = page.locator("[role='option']:visible")
    expect(found).to_have_count(1)
    expect(found).to_contain_text(words)
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    expect(page.get_by_test_id(f"{testid}-row").filter(has_text=words)).to_have_count(1)


def _submit(page: Page, testid: str) -> None:
    with page.expect_navigation():
        page.get_by_test_id(testid).click()


def _new_source(page: Page, server: str, key: str) -> BotCalls:
    page.goto(f"{SECTION}sources/new/")
    page.get_by_test_id("source-name").fill(f"ACME bot {key}")
    page.get_by_test_id("source-login").fill(f"bot-{key.lower()}")
    _pick(page, "source-projects", key)
    page.get_by_test_id("source-require-notice").uncheck()
    _submit(page, "source-save")
    raw_key = page.get_by_test_id("source-minted-key").input_value()
    source_id = db_value("SELECT id FROM conv.sources WHERE name = $1", f"ACME bot {key}")
    return BotCalls(server, int(str(source_id)), raw_key)


def test_a_bot_connects_with_what_the_page_showed_and_a_person_is_erased(
    admin_page: Page, e2e_server: str, api_client: httpx.Client
) -> None:
    page = admin_page
    console = ConsoleErrorTracker().attach(page)
    make_partitions()
    key = _project(api_client)

    # A source; the key is there once, and a reload does not bring it back.
    bot = _new_source(page, e2e_server, key)
    expect(page.get_by_test_id("source-minted")).to_be_visible()
    raw_key = page.get_by_test_id("source-minted-key").input_value()
    page.goto(f"{SECTION}sources/{bot.source_id}/")
    expect(page.get_by_test_id("source-service-account")).to_have_text(f"bot-{key.lower()}")
    assert raw_key not in page.content()

    # A double click makes one more key, and shows it.
    with page.expect_navigation():
        page.get_by_test_id("source-new-key").dblclick()
    expect(page.get_by_test_id("source-minted-key")).to_have_value(re.compile("^spv_"))
    account = "(SELECT service_account_id FROM conv.sources WHERE id = $1)"
    assert db_value(f"SELECT count(*) FROM api_keys WHERE user_id = {account}", bot.source_id) == 2

    # The bot works with it.
    code = api_client.post(f"/api/v1/projects/{key}/conversations/connect-codes/", json={"access": "project"})
    assert code.status_code == 201, code.text
    name = f"Dana {key}"
    dana = {"external_user_id": f"5{key}", "display_name": name, "username": f"dana_{key.lower()}"}
    bot.connect(code.json()["code"], "Harbour rollout")
    bot.says(dana, WORDS)
    bot.says(SAM, "It stays")
    # The newest source is on the last page: other tests leave theirs.
    last = (db_value("SELECT count(*) FROM conv.sources") + 24) // 25
    page.goto(f"{SECTION}sources/?page={last}")
    row = page.get_by_test_id("source-row").filter(has_text=f"ACME bot {key}")
    expect(row.get_by_test_id("source-chats")).to_have_text("1")

    # The erasure: found by name, looked at, confirmed with the exact phrase, done by the worker.
    page.goto(f"{SECTION}erasure/")
    page.get_by_test_id("erasure-new").first.click()
    _pick(page, "erasure-people", name)
    _submit(page, "erasure-preview")
    request_id = int(page.url.rstrip("/").rsplit("/", 1)[1])
    expect(page.get_by_test_id("erasure-who")).to_contain_text(name)
    assert WORDS not in page.content()
    page.get_by_test_id("erasure-phrase").fill("ERASE")
    _submit(page, "erasure-confirm")
    expect(page.get_by_test_id("erasure-phrase-error")).to_be_visible()
    expect(page.get_by_test_id("erasure-phrase")).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_test_id("erasure-phrase-problem")).to_be_focused()
    assert db_value("SELECT count(*) FROM conv.passages WHERE text = $1", WORDS) == 1
    page.get_by_test_id("erasure-phrase").fill(f"ERASE {request_id}")
    _submit(page, "erasure-confirm")
    expect(page.get_by_test_id("erasure-progress")).to_be_visible()
    run_erasures()
    # The page asks by itself: nobody reloads it.
    expect(page.get_by_test_id("erasure-erased")).to_have_text("1", timeout=20_000)
    expect(page.get_by_test_id("erasure-report")).to_have_attribute("data-status", "done")
    expect(page.locator("#erasure-said")).to_contain_text("The erasure is finished")
    assert name not in page.content()
    assert db_value("SELECT count(*) FROM conv.passages WHERE text = $1", WORDS) == 0
    # A history import refuses files older than the last erasure; those of the other tests are.
    db_value("UPDATE conv.erasure_requests SET finished_at = finished_at - interval '30 days' RETURNING id")
    # The refused phrase answers 422, which the browser writes to its console.
    console.errors = [e for e in console.errors if "422" not in str(e)]
    console.assert_no_errors()


def test_a_notice_is_previewed_and_published(admin_page: Page) -> None:
    page = admin_page
    page.goto(f"{SECTION}notice/")
    page.get_by_test_id("notice-organisation").fill("ACME Ltd")
    page.get_by_test_id("notice-contact").fill("privacy@example.com")
    _submit(page, "notice-details-save")
    expect(page.get_by_test_id("notice-saved")).to_be_visible()
    page.goto(f"{SECTION}notice/en/")
    before = page.get_by_test_id("notice-version").count()
    page.get_by_test_id("notice-text").fill(f"[organisation] records this chat ({unique_key()}). Ask [contact].")
    _submit(page, "notice-preview-button")
    expect(page.get_by_test_id("notice-preview-text")).to_contain_text("ACME Ltd records this chat")
    expect(page.get_by_test_id("notice-preview-text")).to_contain_text("Ask privacy@example.com.")
    expect(page.get_by_test_id("notice-preview-text")).to_be_focused()
    expect(page.get_by_test_id("notice-version")).to_have_count(before)
    _submit(page, "notice-publish")
    expect(page.get_by_test_id("notice-published")).to_be_visible()
    expect(page.get_by_test_id("notice-version")).to_have_count(before + 1)


def test_a_second_source_uses_an_account_there_is(admin_page: Page, e2e_server: str, api_client: httpx.Client) -> None:
    page = admin_page
    key = _project(api_client)
    _new_source(page, e2e_server, key)
    page.goto(f"{SECTION}sources/new/")
    page.get_by_test_id("source-name").fill(f"Second bot {key}")
    page.get_by_test_id("source-account-existing").check()
    expect(page.get_by_test_id("source-account-search")).to_be_visible()
    page.get_by_test_id("source-account-search").press_sequentially(f"bot-{key.lower()}")
    expect(page.locator("[role='option']:visible")).to_have_count(1)
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    expect(page.get_by_test_id("source-account-chosen")).to_contain_text(f"bot-{key.lower()}")
    _submit(page, "source-save")
    expect(page.get_by_test_id("source-service-account")).to_have_text(f"bot-{key.lower()}")
    expect(page.get_by_test_id("source-account-chosen")).to_contain_text(f"bot-{key.lower()}")


def test_the_new_source_form_is_worked_with_the_keyboard(admin_page: Page, api_client: httpx.Client) -> None:
    page = admin_page
    keys = [_project(api_client), _project(api_client)]
    page.goto(f"{SECTION}sources/new/")
    page.get_by_test_id("source-name").focus()
    page.keyboard.type("Quay bot")
    page.keyboard.press("Tab")
    expect(page.get_by_test_id("source-account-new")).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(page.get_by_test_id("source-existing-account")).to_be_visible()
    expect(page.get_by_test_id("source-new-account")).to_be_hidden()
    page.keyboard.press("ArrowUp")
    expect(page.get_by_test_id("source-login")).to_be_visible()
    for key in keys:
        _pick(page, "source-projects", key)
    # Taking one off moves the focus to a place that is still there.
    page.get_by_test_id("source-projects-remove").first.focus()
    page.keyboard.press("Enter")
    expect(page.get_by_test_id("source-projects-row")).to_have_count(1)
    expect(page.get_by_test_id("source-projects-search")).to_be_focused()
    # A refused form shows each error and keeps the rest.
    _submit(page, "source-save")
    expect(page.locator("#source-login-error")).to_be_visible()
    expect(page.get_by_test_id("source-login")).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_test_id("source-name")).to_have_value("Quay bot")
    expect(page.get_by_test_id("source-projects-row")).to_have_count(1)


def test_a_client_is_made_and_linked(admin_page: Page, api_client: httpx.Client) -> None:
    page = admin_page
    first, second = _project(api_client), _project(api_client)
    page.goto("/")
    page.get_by_test_id("sidebar-clients").click()
    page.get_by_test_id("client-new").first.click()
    name = f"Harbour Lines {first}"
    page.get_by_test_id("client-name").fill(name)
    _pick(page, "client-projects", first)
    _pick(page, "client-projects", second)
    row = page.get_by_test_id("client-projects-row").filter(has_text=second)
    row.get_by_role("checkbox").check()
    row.get_by_role("radio").check()
    _submit(page, "client-save")
    expect(page.get_by_test_id("client-notice")).to_be_visible()
    expect(page.get_by_test_id("client-project")).to_have_count(2)
    page.get_by_test_id("client-change-projects").click()
    row = page.get_by_test_id("client-projects-row").filter(has_text=second)
    expect(row.get_by_role("checkbox")).to_be_checked()
    expect(row.get_by_role("radio")).to_be_checked()


# ---------------------------------------------------------------------------
# Four viewports
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def filled(e2e_server: str, _admin_auth: tuple, browser) -> list[str]:
    """Pages with long names in them: a source with a chat, a client, a preview."""
    token, cookies = _admin_auth
    make_partitions()
    with httpx.Client(base_url=e2e_server, headers={"Authorization": f"Bearer {token}"}, timeout=20) as api:
        key = _project(api, "ACME Harbour and warehouse operations")
        long_name = f"Harbour Lines International Shipping and Warehouse Services {key}"
        client = api.post("/api/v1/clients/", json={"name": long_name, "projects": [{"key": key}]})
        assert client.status_code == 201, client.text
        context = browser.new_context(base_url=e2e_server)
        context.add_cookies(cookies)
        page = context.new_page()
        bot = _new_source(page, e2e_server, key)
        code = api.post(f"/api/v1/projects/{key}/conversations/connect-codes/", json={"access": "project"})
        bot.connect(code.json()["code"], "Harbour rollout with the warehouse and the night crew")
        number = db_value(
            "SELECT c.number FROM conv.conversations c JOIN projects p ON p.id = c.project_id WHERE p.key = $1", key
        )
        url = f"/api/v1/projects/{key}/conversations/chat/{number}/"
        body = {"client_id": client.json()["id"], "lock_version": api.get(url).json()["lock_version"]}
        linked = api.patch(url, json=body)
        assert linked.status_code == 200, linked.text
        bot.says({**DANA, "external_user_id": f"9{key}"}, WORDS)
        identity = db_value("SELECT id FROM conv.identities WHERE external_user_id = $1", f"9{key}")
        page.goto(f"{SECTION}erasure/new/?people=a:{identity}")
        _submit(page, "erasure-preview")
        preview = page.url.removeprefix(e2e_server)
        context.close()
    one = f"/clients/{client.json()['key']}/"
    return [
        f"{SECTION}sources/",
        f"{SECTION}sources/new/",
        f"{SECTION}sources/{bot.source_id}/",
        f"{SECTION}notice/",
        f"{SECTION}notice/en/",
        f"{SECTION}retention/",
        f"{SECTION}erasure/",
        f"{SECTION}erasure/new/",
        preview,
        "/clients/",
        "/clients/_new/",
        one,
        f"{one}edit/",
        f"{one}projects/",
    ]


def test_no_page_is_wider_than_the_screen(responsive_page: Page, filled: list[str]) -> None:
    wide = []
    for url in filled:
        responsive_page.goto(url)
        expect(responsive_page.locator("h1")).to_have_count(1)
        root = responsive_page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        if root[0] > root[1] + 2:
            wide.append((re.sub(r"\d+", "N", url), root))
    assert not wide
