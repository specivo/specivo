"""The Context panel partial (``/partials/projects/<key>/context/?ref=``) on the issue and wiki pages.

Built on the link review cast (``link_review_helpers``): project ``CPWH`` where
Alex may edit and Priya may only read, both non-admin members (an admin would
pass every check), and ``bot`` / ``loner``, service accounts working for Alex
and for nobody. No embedding model is the default here (AI level 0), so the
Suggested group never shows; its Accept path is in
``test_context_panel_suggestions.py``.
"""

from __future__ import annotations

import html
import re

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.issue import Issue
from specivo.models.relation import IssueRelation
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.services.api_key_service import ApiKeyService
from specivo.services.context_pack_format import compact
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import issue, page, rebuild
from tests.integration.link_review_helpers import Cast, build_cast, use_browser

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PACK = "/api/v1/context-pack/"
_ROW = re.compile(r'data-section="(?P<section>[a-z]+)"|data-ref="(?P<ref>[^"]+)"')


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    """The cast of ``CPW``, at AI level 0 (no default embedding model)."""
    for model in (await db_session.execute(select(EmbeddingModel).where(EmbeddingModel.is_default))).scalars():
        model.is_default = False
    await db_session.flush()
    return await build_cast(db_session, "CPW")


def panel_url(cast: Cast, ref: str) -> str:
    return f"/partials/projects/{cast.world.home.key}/context/?ref={ref}"


def rows_by_section(text: str) -> dict[str, list[str]]:
    """The refs of the panel's rows, in page order, under the section each sits in."""
    out: dict[str, list[str]] = {}
    current = None
    for match in _ROW.finditer(text):
        if match.group("section"):
            current = match.group("section")
            out[current] = []
        elif current is not None:
            out[current].append(html.unescape(match.group("ref")))
    return out


def rest_by_section(data: dict) -> dict[str, list[str]]:
    """The same for the REST answer: every section with items, ``passages`` never (the panel leaves it out)."""
    return {
        s["name"]: [item["ref"] for item in s["items"]]
        for s in data["sections"]
        if s["items"] and s["name"] != "passages"
    }


def copied_text(text: str) -> str:
    found = re.search(r"<textarea[^>]*data-sp-context-text[^>]*>(.*?)</textarea>", text, re.S)
    assert found, "no compact text in the panel"
    return html.unescape(found.group(1))


async def typed_link(db: AsyncSession, cast: Cast, source: WikiPage, target: Issue, link_type: str, **extra) -> None:
    """A typed link from a page to an issue, as accepting a suggested link stores it (confirmed by Alex)."""
    from datetime import UTC, datetime

    values = {
        "origin": "similarity",
        "origin_detail": "mock-model",
        "created_by_id": cast.alex.id,
        "confirmed_by_id": cast.alex.id,
        "confirmed_at": datetime.now(UTC),
        **extra,
    }
    db.add(
        EntityLink(
            source_type="wiki_page",
            source_wiki_page_id=source.id,
            source_project_id=cast.world.home.id,
            kind=KIND_TYPED_LINK,
            target_type="issue",
            target_issue_id=target.id,
            target_project_id=target.project_id,
            target_ref=target.display_key,
            link_type=link_type,
            **values,
        )
    )
    await db.commit()


async def relation(db: AsyncSession, source: Issue, target: Issue, kind: str, by: User, **provenance) -> None:
    values = {"origin": "person", **provenance}
    db.add(
        IssueRelation(issue_from_id=source.id, issue_to_id=target.id, relation_type=kind, created_by_id=by.id, **values)
    )
    await db.commit()


async def scenario(db: AsyncSession, cast: Cast) -> dict:
    """A root issue with a documenting page, a decision, a blocker, a text-linked page and a private issue."""
    world, home = cast.world, cast.world.home
    root = await issue(db, world, home, "Payment retries", "Retry failed payments. See [[Ledger notes]].")
    spec = await page(
        db, world, home, "Retry policy", f"## Backoff\nBackoff doubles each time, see {root.display_key}."
    )
    ledger = await page(db, world, home, "Ledger notes", "The ledger keeps every attempt <b>bold</b>.")
    blocker = await issue(db, world, home, "Gateway <em>timeouts</em>", "The gateway times out under load.")
    secret = await issue(
        db, world, home, "Secret payment vendor", "Nobody but members with private access.", private=True
    )
    await typed_link(db, cast, spec, root, "documents")
    await relation(db, blocker, root, "blocks", cast.alex)
    await relation(db, root, secret, "relates", cast.alex)
    db.add(
        Decision(
            project_id=home.id,
            number=1,
            title="Retry three times",
            statement="We retry a failed payment three times.",
            author_id=cast.alex.id,
            source_issue_id=root.id,
            origin="person",
            created_by_id=cast.alex.id,
        )
    )
    await db.commit()
    await rebuild(db, root, spec, ledger)
    return {"root": root, "spec": spec, "ledger": ledger, "blocker": blocker, "secret": secret}


@pytest.mark.parametrize("who", ["alex", "priya"])
async def test_the_panel_lists_what_the_rest_pack_lists_in_the_same_order(client, db_session, cast, who):
    items = await scenario(db_session, cast)
    root = items["root"].display_key
    await use_browser(client, getattr(cast, who))

    resp = await client.get(panel_url(cast, root))
    assert resp.status_code == 200, resp.text
    rest = await client.get(PACK, params={"ref": root, "budget_tokens": 4000})
    assert rest.status_code == 200, rest.text
    data = rest.json()

    panel = rows_by_section(resp.text)
    assert list(panel.items()) == list(rest_by_section(data).items())  # same sections, same order
    home = cast.world.home.key
    assert panel["specs"] == [f"wiki:{home}/retry-policy", f"wiki:{home}/ledger-notes"]
    assert panel["decisions"] == [f"decision:{home}/1"]
    assert items["blocker"].display_key in panel["issues"]
    # The copied text is the compact form of the same pack (the generated time aside).
    lines = copied_text(resp.text).splitlines()
    expected = compact(data).splitlines()
    assert lines[0] == expected[0] and lines[2:] == expected[2:]


async def test_rows_say_why_in_words_with_provenance_and_escaped_user_text(client, db_session, cast):
    items = await scenario(db_session, cast)
    await use_browser(client, cast.alex)
    text = (await client.get(panel_url(cast, items["root"].display_key))).text

    assert "documents this issue" in text  # the page is the typed link's source
    assert "documented by this issue" not in text
    assert "blocks this issue" in text
    assert "decided in this issue" in text
    assert "linked in the text" in text
    assert f"suggested by similarity, accepted by {cast.alex.login}" in text
    assert f"added by {cast.alex.login}" in text
    assert "Backoff doubles each time" in text
    assert "The ledger keeps every attempt" in text and "<b>bold</b>" not in text
    assert "Gateway &lt;em&gt;timeouts&lt;/em&gt;" in text and "<em>timeouts" not in text  # titles are escaped
    assert 'class="sp-context-rank"' in text
    assert 'data-testid="context-copy"' in text
    assert 'data-section="suggested"' not in text  # AI level 0: no Suggested group
    assert 'data-section="passages"' not in text


async def test_a_reader_sees_no_row_count_or_key_of_a_hidden_issue(client, db_session, cast):
    items = await scenario(db_session, cast)
    secret = items["secret"]
    await use_browser(client, cast.priya)
    text = (await client.get(panel_url(cast, items["root"].display_key))).text
    assert secret.display_key not in text
    assert "Secret payment vendor" not in text
    issues = rows_by_section(text)["issues"]
    assert issues == [items["blocker"].display_key]
    # Nothing hidden is counted: at the smallest budget, the panel's "not shown" counts are the pack's own.
    tight = (await client.get(panel_url(cast, items["root"].display_key) + "&budget=500")).text
    rest = (await client.get(PACK, params={"ref": items["root"].display_key, "budget_tokens": 500})).json()
    assert secret.display_key not in str(rest)
    for section in rest["sections"]:
        if section["name"] == "passages":
            continue
        if section["omitted"]:
            n = section["omitted"]
            assert re.search(rf'data-section="{section["name"]}".*?(\({n} not shown\)|{n} more item)', tight, re.S)
    assert next(s for s in rest["sections"] if s["name"] == "issues")["omitted"] == 0


async def test_a_hidden_root_answers_like_a_missing_one(client, db_session, cast):
    items = await scenario(db_session, cast)
    await use_browser(client, cast.priya)
    hidden = await client.get(panel_url(cast, items["secret"].display_key))
    missing = await client.get(panel_url(cast, f"{cast.world.home.key}-9999"))
    malformed = await client.get(panel_url(cast, "tag:nothing"))
    assert hidden.status_code == missing.status_code == malformed.status_code == 404
    assert hidden.text == missing.text == malformed.text
    assert items["secret"].display_key not in hidden.text


async def test_a_ref_of_another_project_than_the_address_is_not_found(client, db_session, cast):
    world = cast.world
    items = await scenario(db_session, cast)
    elsewhere = await issue(db_session, world, world.hidden, "Other project")
    await use_browser(client, cast.alex)
    wrong_project = await client.get(f"/partials/projects/{world.hidden.key}/context/?ref={items['root'].display_key}")
    assert wrong_project.status_code == 404
    unreachable = await client.get(panel_url(cast, elsewhere.display_key))
    assert unreachable.status_code == 404
    assert elsewhere.display_key not in unreachable.text


async def test_a_non_member_gets_not_found(client, db_session, cast):
    items = await scenario(db_session, cast)
    outsider = UserFactory.build(login="cpw_outsider", status="active")
    db_session.add(outsider)
    await db_session.commit()
    await use_browser(client, outsider)
    resp = await client.get(panel_url(cast, items["root"].display_key))
    assert resp.status_code == 404
    assert "Payment retries" not in resp.text


async def test_a_budget_out_of_bounds_is_a_bad_request(client, db_session, cast):
    items = await scenario(db_session, cast)
    await use_browser(client, cast.alex)
    resp = await client.get(panel_url(cast, items["root"].display_key) + "&budget=10")
    assert resp.status_code == 400
    garbage = await client.get(panel_url(cast, items["root"].display_key) + "&budget=abc")
    assert garbage.status_code == 400 and garbage.text == resp.text


async def test_a_decision_is_not_a_panel_root(client, db_session, cast):
    await scenario(db_session, cast)
    await use_browser(client, cast.alex)
    decision = await client.get(panel_url(cast, f"decision:{cast.world.home.key}/1"))
    missing = await client.get(panel_url(cast, f"{cast.world.home.key}-9999"))
    assert decision.status_code == missing.status_code == 404 and decision.text == missing.text


async def test_a_decision_from_the_panel_with_a_forged_budget_still_shows_the_panel(client, db_session, cast):
    items = await scenario(db_session, cast)
    await use_browser(client, cast.alex)
    data = {
        "ref": items["root"].display_key,
        "other_ref": f"wiki:{cast.world.home.key}/ledger-notes",
        "op": "dismiss",
        "view": "context",
    }
    for budget in ("10", "999999", "abc"):
        resp = await client.post("/partials/link-suggestions/", data={**data, "budget": budget})
        assert resp.status_code == 200, resp.text
        assert 'data-testid="context-panel"' in resp.text


async def test_a_decision_on_a_hidden_root_answers_like_a_missing_one(client, db_session, cast):
    items = await scenario(db_session, cast)
    await use_browser(client, cast.priya)
    base = {"other_ref": items["blocker"].display_key, "op": "dismiss", "view": "context"}
    hidden = await client.post("/partials/link-suggestions/", data={**base, "ref": items["secret"].display_key})
    missing = await client.post("/partials/link-suggestions/", data={**base, "ref": f"{cast.world.home.key}-9999"})
    assert hidden.status_code == missing.status_code == 404
    assert hidden.text == missing.text and items["secret"].display_key not in hidden.text


async def test_the_page_carries_the_tab_but_not_the_panel(client, db_session, cast):
    items = await scenario(db_session, cast)
    await use_browser(client, cast.priya)
    root = items["root"].display_key
    resp = await client.get(f"/issue/{root}/")
    assert resp.status_code == 200, resp.text
    assert 'data-testid="context-tab"' in resp.text
    assert f'hx-get="/partials/projects/{cast.world.home.key}/context/?ref={root}"' in resp.text
    assert 'hx-trigger="sp-show-tab-context from:body once"' in resp.text
    # The issue form carries the (hidden) documentation hint, whose text is not the panel's.
    page = resp.text.replace("No wiki page documents this issue.", "")
    assert "sp-context-panel" not in page and "documents this issue" not in page

    resp = await client.get(f"/projects/{cast.world.home.key}/wiki/retry-policy/")
    assert resp.status_code == 200, resp.text
    assert 'data-testid="wiki-context-block"' in resp.text
    assert "context/?ref=wiki%3ACPWH/retry-policy" in resp.text
    assert "sp-context-panel" not in resp.text


async def test_the_wiki_page_panel_matches_its_pack(client, db_session, cast):
    items = await scenario(db_session, cast)
    await use_browser(client, cast.priya)
    ref = f"wiki:{cast.world.home.key}/retry-policy"
    resp = await client.get(panel_url(cast, ref))
    assert resp.status_code == 200, resp.text
    rest = (await client.get(PACK, params={"ref": ref, "budget_tokens": 4000})).json()
    assert list(rows_by_section(resp.text).items()) == list(rest_by_section(rest).items())
    assert items["root"].display_key in rows_by_section(resp.text)["issues"]
    assert "documented by this page" in resp.text  # the page documents the issue


async def test_provenance_on_behalf_autonomous_and_unknown_read_differently(client, db_session, cast):
    world = cast.world
    root = await issue(db_session, world, world.home, "Root")
    agents = [await issue(db_session, world, world.home, f"Agent link {n}") for n in range(3)]
    await relation(
        db_session, agents[0], root, "relates", cast.bot, origin="agent", created_on_behalf_of_id=cast.alex.id
    )
    await relation(db_session, agents[1], root, "relates", cast.loner, origin="agent", created_autonomous=True)
    await relation(db_session, agents[2], root, "relates", cast.bot, origin="agent")
    await use_browser(client, cast.alex)
    text = (await client.get(panel_url(cast, root.display_key))).text
    assert f"added by {cast.bot.login} on behalf of {cast.alex.login}" in text
    assert f"added by {cast.loner.login} (autonomous)" in text
    assert f"added by {cast.bot.login}, on behalf of: unknown" in text


async def test_an_accept_by_an_agent_is_not_shown_as_confirmed_by_a_person(client, db_session, cast):
    from datetime import UTC, datetime

    world = cast.world
    root = await issue(db_session, world, world.home, "Root")
    spec = await page(db_session, world, world.home, "Agent accepted", "Spec.")
    key, _raw = await ApiKeyService().create_key(db_session, user_id=cast.bot.id, name="bot-key")
    await db_session.commit()
    await typed_link(
        db_session,
        cast,
        spec,
        root,
        "documents",
        confirmed_by_id=cast.bot.id,
        confirmed_via_api_key_id=key.id,
        confirmed_on_behalf_of_id=cast.alex.id,
        confirmed_at=datetime.now(UTC),
    )
    await use_browser(client, cast.alex)
    text = (await client.get(panel_url(cast, root.display_key))).text
    assert f"accepted by {cast.bot.login} on behalf of {cast.alex.login}" in text
    assert f"accepted by {cast.alex.login}" not in text


async def test_the_empty_state_offers_add_link_to_whoever_may_link(client, db_session, cast):
    world = cast.world
    lonely = await issue(db_session, world, world.home, "Lonely issue")
    await page(db_session, world, world.home, "Lonely page", "Nothing here.")

    await use_browser(client, cast.alex)
    text = (await client.get(panel_url(cast, lonely.display_key))).text
    assert 'data-testid="context-empty"' in text and "Nothing is linked yet." in text
    assert 'data-testid="context-add-link"' in text and 'href="#relations"' in text
    page_text = (await client.get(panel_url(cast, f"wiki:{world.home.key}/lonely-page"))).text
    assert f'href="/projects/{world.home.key}/wiki/lonely-page/edit/"' in page_text

    await use_browser(client, cast.priya)
    text = (await client.get(panel_url(cast, lonely.display_key))).text
    assert "Nothing is linked yet." in text and 'data-testid="context-add-link"' not in text


async def test_show_more_doubles_the_budget_and_marks_the_section_to_focus(client, db_session, cast):
    world = cast.world
    notes = " ".join(f"[[Note {n}]]" for n in range(8))
    root = await issue(db_session, world, world.home, "Root with notes", f"See {notes}.")
    for n in range(8):
        await page(db_session, world, world.home, f"Note {n}", "A long note about payments. " * 12)
    await rebuild(db_session, root)
    await use_browser(client, cast.alex)

    first = await client.get(panel_url(cast, root.display_key) + "&budget=500")
    assert first.status_code == 200, first.text
    assert 'data-testid="context-show-more"' in first.text
    assert 'name="budget" value="1000"' in first.text and 'name="focus" value="specs"' in first.text
    shown = len(rows_by_section(first.text)["specs"])

    more = await client.get(panel_url(cast, root.display_key) + "&budget=1000&focus=specs")
    assert more.status_code == 200
    assert len(rows_by_section(more.text)["specs"]) > shown
    assert re.search(r'id="sp-context-h-specs" tabindex="-1" data-sp-swap-focus', more.text)
    rest = (await client.get(PACK, params={"ref": root.display_key, "budget_tokens": 1000})).json()
    assert list(rows_by_section(more.text).items()) == list(rest_by_section(rest).items())


async def test_an_anonymous_request_is_sent_to_log_in(client, db_session, cast):
    items = await scenario(db_session, cast)
    resp = await client.get(panel_url(cast, items["root"].display_key))
    assert resp.status_code in (302, 303, 307)
    assert "Payment retries" not in resp.text
