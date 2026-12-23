"""The glossary web pages: the list, a concept's page, and their writes (aliases, Reject, promote, merge).

The world is :mod:`tests.integration.glossary_world` (prefix ``GPG``): ``recorder``
curates (view issues and wiki, manage glossary); ``reader`` only views issues,
``wiki_reader`` only the wiki; ``manager`` holds every permission and alone sees the
private issue ``secret``; ``outsider`` is no member. Hidden things are checked to be
absent from the whole HTML, not only by status code or by a count. No AI provider is
configured: nothing here can call a model.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.models.member import Member, MemberRole
from specivo.models.provenance import ORIGIN_LLM, ORIGIN_RULE
from specivo.models.user import User
from specivo.services.concept_extraction import ENABLED_SETTING
from specivo.services.permission_service import clear_role_cache
from specivo.testing.browser_client import browser_cookies
from tests.integration.decision_world import _issue
from tests.integration.glossary_world import World, build_glossary_world, create, extracted
from tests.integration.meeting_world import _role

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET_EXCERPT = "the vendor discount clause stays between us"
OPEN_EXCERPT = "we pick the database for single sign-on"

#: Every control that writes; none may show to a reader without the permission.
WRITE_CONTROLS = (
    'data-testid="glossary-new"',
    'data-testid="glossary-alias-form"',
    'data-testid="glossary-alias-remove"',
    'data-testid="glossary-edit-form"',
    'data-testid="glossary-archive"',
    'data-testid="glossary-restore"',
    'data-testid="glossary-promote"',
    'data-testid="glossary-merge"',
    'data-testid="glossary-mention-reject"',
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_glossary_world(db_session, "GPG")


def cookies(user: User) -> dict[str, str]:
    """*user* in a browser session: rejecting a suggested mention is a person's act at the browser."""
    return browser_cookies(user)


async def get(client: AsyncClient, world: World, who: str | None, url: str, **headers: str) -> Response:
    jar = cookies(world.user(who)) if who is not None else {}
    return await client.get(url, cookies=jar, headers=headers, follow_redirects=False)


async def post_form(
    client: AsyncClient, world: World, who: str, url: str, data: Mapping[str, object] | None = None, **headers: str
) -> Response:
    user = world.user(who)
    page = await client.get(f"/projects/{world.project.key}/", cookies=cookies(user))
    csrf = ""
    for key, value in page.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith("csrf_token="):
            csrf = value.split("=", 1)[1].split(";")[0].strip()
    body = {"csrf_token": csrf, **{k: str(v) for k, v in (data or {}).items()}}
    return await client.post(
        url,
        data=body,
        cookies={**cookies(user), "csrf_token": csrf},
        headers={"x-csrf-token": csrf, **headers},
        follow_redirects=False,
    )


def list_url(world: World, query: str = "") -> str:
    return f"/projects/{world.prefix}/glossary/" + (f"?{query}" if query else "")


def concept_url(world: World, concept_id: int, rest: str = "") -> str:
    return f"/projects/{world.prefix}/glossary/{concept_id}/{rest}"


def mention_rows(html: str) -> int:
    return html.count('data-testid="glossary-mention"')


def total_of(html: str) -> int:
    found = re.search(r'data-testid="glossary-mention-total">(\d+)<', html)
    assert found is not None, "no mention total on the page"
    return int(found.group(1))


def list_count(html: str, concept_id: int) -> int:
    row = re.search(rf'data-concept="{concept_id}">.*?data-count="(\d+)"', html, re.S)
    assert row is not None, f"concept {concept_id} is not listed"
    return int(row.group(1))


async def mention(
    db: AsyncSession, concept_id: int, *, issue: int | None = None, page: int | None = None, **fields: object
) -> ConceptMention:
    row = ConceptMention(
        concept_id=concept_id,
        source_issue_id=issue,
        source_wiki_page_id=page,
        passage=str(fields.pop("passage", "single sign-on")),
        span_start=0,
        span_end=3,
        confidence=float(fields.pop("confidence", 1.0)),
        origin=str(fields.pop("origin", ORIGIN_RULE)),
        **fields,
    )
    db.add(row)
    await db.commit()
    return row


async def extraction_on(db: AsyncSession, world: World) -> None:
    world.project.settings = {**(world.project.settings or {}), ENABLED_SETTING: True}
    await db.commit()


# ---------------------------------------------------------------------------
# Who may open the pages, and who sees write controls
# ---------------------------------------------------------------------------


async def test_a_curator_sees_the_list_and_the_concept_with_every_control(client: AsyncClient, world: World):
    sso = await create(client, world)
    listed = await get(client, world, "recorder", list_url(world))
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "private, no-store"
    assert "Single sign-on" in listed.text and "OIDC login" in listed.text
    assert 'data-testid="glossary-new"' in listed.text
    assert 'data-testid="sidebar-glossary"' in listed.text

    page = await get(client, world, "recorder", concept_url(world, sso["id"]))
    assert page.status_code == 200
    for control in ("glossary-alias-form", "glossary-alias-remove", "glossary-edit-form", "glossary-archive"):
        assert f'data-testid="{control}"' in page.text


@pytest.mark.parametrize("who", ["reader", "wiki_reader"])
async def test_a_viewer_reads_both_pages_without_any_edit_control(client: AsyncClient, world: World, who: str):
    sso = await create(client, world, description="Signing in once\nfor every tool.")
    listed = await get(client, world, who, list_url(world))
    page = await get(client, world, who, concept_url(world, sso["id"]))
    assert listed.status_code == 200 and page.status_code == 200
    assert "Single sign-on" in listed.text
    assert "Signing in once\nfor every tool." in page.text
    for html in (listed.text, page.text):
        for control in WRITE_CONTROLS:
            assert control not in html, control
    # The writes themselves are refused too.
    refused = await post_form(client, world, who, concept_url(world, sso["id"], "aliases/add/"), {"term": "Login"})
    assert refused.status_code == 403
    assert (await get(client, world, who, f"{list_url(world)}new/")).status_code == 403
    assert (await get(client, world, who, f"{list_url(world)}match-count/?term=database")).status_code == 403


async def test_knowledge_navigation_is_hidden_when_the_reader_cannot_open_it(client, db_session, world):
    from specivo.models.role import Role
    from specivo.services.permission_service import clear_role_cache

    nav_path = f"/partials/projects/{world.project.key}/knowledge-navigation/"
    allowed = await get(client, world, "reader", nav_path)
    assert 'data-testid="sidebar-glossary"' in allowed.text
    assert 'data-testid="sidebar-graph"' in allowed.text
    assert 'data-testid="sidebar-decisions"' in allowed.text

    role = await db_session.scalar(select(Role).where(Role.name == f"{world.prefix} Reader"))
    assert role is not None
    role.permissions = []
    await db_session.commit()
    clear_role_cache(db_session)

    overview = await get(client, world, "reader", f"/projects/{world.project.key}/")
    assert overview.status_code == 200 and 'data-testid="sidebar-glossary"' not in overview.text
    assert 'data-testid="sidebar-decisions"' not in overview.text
    hidden = await get(client, world, "reader", nav_path)
    assert hidden.status_code == 200
    assert 'data-testid="sidebar-glossary"' not in hidden.text
    assert 'data-testid="sidebar-graph"' not in hidden.text
    assert 'data-testid="sidebar-decisions"' not in hidden.text


async def test_a_non_member_gets_the_project_404_and_a_visitor_the_login(client: AsyncClient, world: World):
    sso = await create(client, world)
    for url in (list_url(world), concept_url(world, sso["id"])):
        assert (await get(client, world, "outsider", url)).status_code == 404
        signed_out = await get(client, world, None, url)
        assert signed_out.status_code in (302, 303)
        assert "/login" in signed_out.headers["location"]
    unknown = await get(client, world, "recorder", "/projects/NOPE/glossary/")
    assert unknown.status_code == 404


async def test_a_member_who_may_read_neither_issues_nor_wiki_gets_404(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    sso = await create(client, world)
    role = await _role(db_session, "GPG Time only", ["log_time"])
    member = await db_session.scalar(
        select(Member).where(Member.project_id == world.project.id, Member.user_id == world.user("reader").id)
    )
    assert member is not None
    await db_session.execute(MemberRole.__table__.delete().where(MemberRole.member_id == member.id))
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await get(client, world, "reader", list_url(world))).status_code == 404
    assert (await get(client, world, "reader", concept_url(world, sso["id"]))).status_code == 404


async def test_an_unknown_concept_is_404(client: AsyncClient, world: World):
    assert (await get(client, world, "recorder", concept_url(world, 999_999))).status_code == 404


# ---------------------------------------------------------------------------
# Mentions: only what the reader may see, and counts equal the rows
# ---------------------------------------------------------------------------


async def test_a_mention_in_a_private_issue_is_hidden_with_its_excerpt(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    sso = await create(client, world)
    await mention(db_session, sso["id"], issue=world.issues["secret"].id, passage=SECRET_EXCERPT)

    hidden = await get(client, world, "recorder", concept_url(world, sso["id"]))
    assert total_of(hidden.text) == 0 and mention_rows(hidden.text) == 0
    assert SECRET_EXCERPT not in hidden.text
    assert "Secret vendor terms" not in hidden.text
    assert list_count((await get(client, world, "recorder", list_url(world))).text, sso["id"]) == 0

    # Positive control: the manager may see the private issue, and so its mention.
    seen = await get(client, world, "manager", concept_url(world, sso["id"]))
    assert total_of(seen.text) == 1 and mention_rows(seen.text) == 1
    assert SECRET_EXCERPT in seen.text and "Secret vendor terms" in seen.text
    assert list_count((await get(client, world, "manager", list_url(world))).text, sso["id"]) == 1


async def test_counts_equal_the_rows_shown_for_each_reader(client: AsyncClient, world: World, db_session: AsyncSession):
    sso = await create(client, world)
    await mention(db_session, sso["id"], issue=world.issues["open"].id, passage=OPEN_EXCERPT)
    await mention(db_session, sso["id"], issue=world.issues["secret"].id, passage=SECRET_EXCERPT)
    await mention(db_session, sso["id"], page=world.page.id, passage="design notes on single sign-on")
    # A suggestion below the threshold is not a mention yet: counted nowhere, shown nowhere.
    base = world.issues["open"]
    extra = await _issue(
        db_session,
        world.project,
        3,
        world.user("manager"),
        (base.tracker_id, base.status_id, base.priority_id),
        subject="Tune the cache",
    )
    await mention(db_session, sso["id"], issue=extra.id, passage="a weak guess", confidence=0.1, origin=ORIGIN_LLM)

    expected = {"manager": 3, "recorder": 2, "reader": 1, "wiki_reader": 1}
    for who, count in expected.items():
        page = (await get(client, world, who, concept_url(world, sso["id"]))).text
        listed = (await get(client, world, who, list_url(world))).text
        assert total_of(page) == mention_rows(page) == list_count(listed, sso["id"]) == count, who
        groups = re.findall(r'data-testid="glossary-group-count">(\d+)<', page)
        assert sum(int(n) for n in groups) == count, who
    wiki_only = (await get(client, world, "wiki_reader", concept_url(world, sso["id"]))).text
    assert "a weak guess" not in (await get(client, world, "manager", concept_url(world, sso["id"]))).text
    assert OPEN_EXCERPT not in wiki_only and "design notes on single sign-on" in wiki_only


# ---------------------------------------------------------------------------
# The extracted toggle
# ---------------------------------------------------------------------------


async def test_the_extracted_toggle_shows_only_while_the_project_extracts(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    await create(client, world)
    found = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    off = (await get(client, world, "manager", list_url(world, "extracted=1"))).text
    assert 'data-testid="glossary-show-extracted"' not in off
    assert "Release train" not in off

    await extraction_on(db_session, world)
    plain = (await get(client, world, "manager", list_url(world))).text
    assert 'data-testid="glossary-show-extracted"' in plain
    assert "Release train" not in plain
    shown = (await get(client, world, "manager", list_url(world, "extracted=1"))).text
    assert f'data-concept="{found.id}"' in shown
    assert 'data-testid="glossary-extracted"' in shown


async def test_the_filter_answers_htmx_with_the_results_and_the_url(client: AsyncClient, world: World):
    await create(client, world)
    await create(client, world, name="Billing", aliases=["invoices"], kind="feature")
    resp = await get(
        client,
        world,
        "reader",
        list_url(world, "q=invoi"),
        **{"HX-Request": "true", "HX-Target": "sp-glossary-results"},
    )
    assert resp.status_code == 200
    assert resp.text.lstrip().startswith('<div id="sp-glossary-results"')
    assert "Billing" in resp.text and "Single sign-on" not in resp.text
    assert resp.headers["HX-Push-Url"].endswith("/projects/GPG/glossary/?q=invoi")
    by_kind = (await get(client, world, "reader", list_url(world, "kind=feature"))).text
    assert "Billing" in by_kind and "Single sign-on" not in by_kind


async def test_an_empty_glossary_explains_aliases(client: AsyncClient, world: World):
    html = (await get(client, world, "reader", list_url(world))).text
    assert 'data-testid="glossary-empty"' in html
    assert "no AI model is needed" in html


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


async def test_creating_a_concept_opens_it_and_a_taken_name_says_who_holds_it(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    made = await post_form(
        client, world, "recorder", f"{list_url(world)}new/", {"name": "Release train", "kind": "decision"}
    )
    assert made.status_code == 303, made.text
    concept = await db_session.scalar(
        select(EntityConcept).where(EntityConcept.project_id == world.project.id, EntityConcept.name == "Release train")
    )
    assert concept is not None and concept.kind == "decision" and concept.curated_at is not None
    assert made.headers["location"].endswith(concept_url(world, concept.id) + "?notice=created")

    taken = await post_form(client, world, "recorder", f"{list_url(world)}new/", {"name": "release TRAIN"})
    assert taken.status_code == 422
    assert "is already a name or alias of “Release train”" in taken.text
    assert 'aria-invalid="true"' in taken.text


async def test_the_dry_run_counts_what_the_term_would_match(client: AsyncClient, world: World):
    resp = await get(client, world, "recorder", f"{list_url(world)}match-count/?term=database")
    assert resp.status_code == 200
    assert 'data-issues="1"' in resp.text and 'data-pages="0"' in resp.text
    # The private issue's subject is not counted for a reader who may not see it.
    secret = await get(client, world, "recorder", f"{list_url(world)}match-count/?term=vendor")
    manager = await get(client, world, "manager", f"{list_url(world)}match-count/?term=vendor")
    assert 'data-issues="0"' in secret.text and 'data-issues="1"' in manager.text
    bad = await get(client, world, "recorder", f"{list_url(world)}match-count/?term=x")
    assert bad.status_code == 200 and 'data-testid="glossary-count-error"' in bad.text


async def test_adding_and_removing_aliases_swaps_the_editor(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    sso = await create(client, world, aliases=[])

    async def mentions_must_not_reload(*_args, **_kwargs):
        raise AssertionError("an alias write must not reload the mentions")

    monkeypatch.setattr("specivo.services.glossary_pages.mention_groups", mentions_must_not_reload)
    added = await post_form(
        client, world, "recorder", concept_url(world, sso["id"], "aliases/add/"), {"term": "CI", "match_case": "1"}
    )
    assert added.status_code == 200
    assert added.text.lstrip().startswith('<section class="sp-glossary-aliases"')
    assert 'data-term="CI"' in added.text and "Aa" in added.text
    term = await db_session.scalar(
        select(ConceptTerm).where(ConceptTerm.concept_id == sso["id"], ConceptTerm.term == "CI")
    )
    assert term is not None and term.match_case is True

    # A name another concept holds (folded the same way) is refused, and the field keeps what was typed.
    await create(client, world, name="Release train", aliases=[])
    taken = await post_form(
        client, world, "recorder", concept_url(world, sso["id"], "aliases/add/"), {"term": "release TRAIN"}
    )
    assert taken.status_code == 200
    assert 'data-testid="glossary-alias-error"' in taken.text and 'value="release TRAIN"' in taken.text
    assert "Release train" in taken.text

    removed = await post_form(
        client, world, "recorder", concept_url(world, sso["id"], "aliases/remove/"), {"term": "CI"}
    )
    assert removed.status_code == 200 and 'data-term="CI"' not in removed.text


async def test_reject_removes_the_mention_and_needs_the_edit_permission(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    sso = await create(client, world)
    row = await mention(
        db_session, sso["id"], issue=world.issues["open"].id, passage=OPEN_EXCERPT, origin=ORIGIN_LLM, confidence=0.9
    )
    # The curator may manage the glossary but not edit issues: no Reject, and a refused post changes nothing.
    curator = (await get(client, world, "recorder", concept_url(world, sso["id"]))).text
    assert 'data-testid="glossary-mention-reject"' not in curator
    refused = await post_form(
        client, world, "recorder", concept_url(world, sso["id"], "mentions/reject/"), {"edge": f"mention:{row.id}"}
    )
    assert refused.status_code == 200 and 'data-testid="glossary-mentions-error"' in refused.text
    await db_session.refresh(row)
    assert row.rejected_at is None

    manager = (await get(client, world, "manager", concept_url(world, sso["id"]))).text
    assert 'data-testid="glossary-mention-reject"' in manager
    done = await post_form(
        client, world, "manager", concept_url(world, sso["id"], "mentions/reject/"), {"edge": f"mention:{row.id}"}
    )
    assert done.status_code == 200 and 'data-testid="glossary-mentions-done"' in done.text
    assert OPEN_EXCERPT not in done.text and total_of(done.text) == 0
    await db_session.refresh(row)
    assert row.rejected_at is not None
    assert OPEN_EXCERPT not in (await get(client, world, "manager", concept_url(world, sso["id"]))).text


async def test_reject_refuses_a_mention_of_another_concept(client: AsyncClient, world: World, db_session: AsyncSession):
    sso = await create(client, world)
    other = await create(client, world, name="Billing", aliases=[])
    row = await mention(db_session, other["id"], issue=world.issues["open"].id, origin=ORIGIN_LLM, confidence=0.9)
    resp = await post_form(
        client, world, "manager", concept_url(world, sso["id"], "mentions/reject/"), {"edge": f"mention:{row.id}"}
    )
    assert 'data-testid="glossary-mentions-error"' in resp.text
    await db_session.refresh(row)
    assert row.rejected_at is None


async def test_promote_and_merge_answer_the_page_part_and_the_merged_concept_leaves_the_list(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    await extraction_on(db_session, world)
    sso = await create(client, world)
    promoted = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    duplicate = await extracted(db_session, world, "Sign-on portal", "sign-on portal", {"open": 0.9})

    page = (await get(client, world, "recorder", concept_url(world, duplicate.id))).text
    assert 'data-testid="glossary-promote"' in page and 'data-testid="glossary-merge"' in page

    resp = await post_form(client, world, "recorder", concept_url(world, promoted.id, "promote/"))
    assert resp.status_code == 200
    assert resp.text.lstrip().startswith('<div class="sp-glossary-concept"')
    assert 'data-testid="glossary-extracted"' not in resp.text and 'data-testid="glossary-alias-form"' in resp.text

    confirm = await get(client, world, "recorder", concept_url(world, duplicate.id, f"merge/confirm/?into={sso['id']}"))
    assert 'data-testid="glossary-merge-confirm"' in confirm.text
    merged = await post_form(client, world, "recorder", concept_url(world, duplicate.id, "merge/"), {"into": sso["id"]})
    assert merged.status_code == 200
    assert merged.headers["HX-Push-Url"].endswith(concept_url(world, sso["id"]))
    assert 'data-term="Sign-on portal"' in merged.text
    gone = await db_session.scalar(select(func.count()).where(EntityConcept.id == duplicate.id))
    assert gone == 0
    listed = (await get(client, world, "recorder", list_url(world, "extracted=1"))).text
    assert f'data-concept="{duplicate.id}"' not in listed and f'data-concept="{sso["id"]}"' in listed
    assert (await get(client, world, "recorder", concept_url(world, duplicate.id))).status_code == 404


async def test_archive_and_restore(client: AsyncClient, world: World):
    sso = await create(client, world)
    archived = await post_form(client, world, "recorder", concept_url(world, sso["id"], "archive/"))
    assert archived.status_code == 303 and archived.headers["location"].endswith("?notice=archived")
    assert f'data-concept="{sso["id"]}"' not in (await get(client, world, "recorder", list_url(world))).text
    assert f'data-concept="{sso["id"]}"' in (await get(client, world, "recorder", list_url(world, "archived=1"))).text
    page = (await get(client, world, "recorder", concept_url(world, sso["id"]))).text
    assert 'data-testid="glossary-restore"' in page and 'data-testid="glossary-alias-form"' not in page
    restored = await post_form(client, world, "recorder", concept_url(world, sso["id"], "restore/"))
    assert restored.status_code == 303 and restored.headers["location"].endswith("?notice=restored")


async def test_names_and_excerpts_with_markup_are_escaped(client: AsyncClient, world: World, db_session: AsyncSession):
    sso = await create(client, world, name="Term <b>Bold</b> end", aliases=[], description="<script>x()</script>")
    await mention(db_session, sso["id"], issue=world.issues["open"].id, passage="<img src=x onerror=y>")
    html = (await get(client, world, "manager", concept_url(world, sso["id"]))).text
    assert "<b>Bold</b>" not in html and "Term &lt;b&gt;Bold&lt;/b&gt; end" in html
    assert "<script>x()</script>" not in html and "<img src=x" not in html


# ---------------------------------------------------------------------------
# Refusals of every write, ids of another project, ids out of range
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["reader", "wiki_reader"])
async def test_a_viewer_is_refused_on_every_write_and_nothing_changes(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str
):
    await extraction_on(db_session, world)
    sso = await create(client, world)
    found = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    found_id = found.id
    writes = [
        (concept_url(world, sso["id"], "edit/"), {"name": "", "kind": "term"}),
        (concept_url(world, sso["id"], "edit/"), {"name": "Renamed", "kind": "term"}),
        (concept_url(world, sso["id"], "aliases/add/"), {"term": ""}),
        (concept_url(world, sso["id"], "aliases/remove/"), {"term": "SSO"}),
        (concept_url(world, sso["id"], "archive/"), {}),
        (concept_url(world, sso["id"], "restore/"), {}),
        (concept_url(world, found_id, "promote/"), {}),
        (concept_url(world, found_id, "merge/"), {"into": sso["id"]}),
    ]
    # An extracted concept a reader cannot see through a mention is 404 to them; either way, refused.
    for url, data in writes:
        assert (await post_form(client, world, who, url, data)).status_code in (403, 404), url
    for url, data in writes[:6]:
        assert (await post_form(client, world, who, url, data)).status_code == 403, url
    confirm = await get(client, world, who, concept_url(world, found_id, f"merge/confirm/?into={sso['id']}"))
    assert confirm.status_code in (403, 404)
    db_session.expire_all()
    kept = await db_session.get(EntityConcept, sso["id"])
    assert kept is not None and kept.name == "Single sign-on" and kept.archived_at is None
    terms = await db_session.scalars(select(ConceptTerm.term).where(ConceptTerm.concept_id == sso["id"]))
    assert "SSO" in set(terms)
    promoted = await db_session.get(EntityConcept, found_id)
    assert promoted is not None and promoted.curated_at is None


async def test_a_concept_of_another_project_is_not_found_here(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    await extraction_on(db_session, world)
    elsewhere = EntityConcept(
        project_id=world.other.id,
        name="Payroll export",
        normalized="payroll export",
        kind="term",
        curated_at=func.now(),
    )
    db_session.add(elsewhere)
    await db_session.commit()
    duplicate = await extracted(db_session, world, "Sign-on portal", "sign-on portal", {"open": 0.9})

    for rest in ("", "mentions/?source=issue&page=2", f"merge/confirm/?into={duplicate.id}"):
        assert (await get(client, world, "manager", concept_url(world, elsewhere.id, rest))).status_code == 404
    for rest, data in (("edit/", {"name": "Taken over", "kind": "term"}), ("archive/", {}), ("promote/", {})):
        resp = await post_form(client, world, "manager", concept_url(world, elsewhere.id, rest), data)
        assert resp.status_code == 404, rest

    confirm = await get(
        client, world, "manager", concept_url(world, duplicate.id, f"merge/confirm/?into={elsewhere.id}")
    )
    assert 'data-testid="glossary-merge-error"' in confirm.text and "Payroll export" not in confirm.text
    merged = await post_form(
        client, world, "manager", concept_url(world, duplicate.id, "merge/"), {"into": elsewhere.id}
    )
    assert merged.status_code == 200 and 'data-testid="glossary-body-error"' in merged.text
    assert await db_session.scalar(select(func.count()).where(EntityConcept.id == duplicate.id)) == 1


async def test_an_extracted_concept_is_not_found_once_extraction_is_off(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    found = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    assert (await get(client, world, "manager", concept_url(world, found.id))).status_code == 404


async def test_ids_out_of_range_in_a_form_are_refused_without_an_error_page(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    await extraction_on(db_session, world)
    sso = await create(client, world)
    duplicate = await extracted(db_session, world, "Sign-on portal", "sign-on portal", {"open": 0.9})
    for edge in ("mention:9999999999", "mention:0", "mention:１２", "issue:1"):
        resp = await post_form(
            client, world, "manager", concept_url(world, sso["id"], "mentions/reject/"), {"edge": edge}
        )
        assert resp.status_code == 200 and 'data-testid="glossary-mentions-error"' in resp.text, edge
    for into in ("9999999999", "0", "x"):
        resp = await post_form(client, world, "manager", concept_url(world, duplicate.id, "merge/"), {"into": into})
        assert resp.status_code == 200 and 'data-testid="glossary-body-error"' in resp.text, into


async def test_a_rule_mention_needs_the_glossary_permission_to_reject_and_a_page_mention_manage_wiki(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    sso = await create(client, world)
    rule = await mention(db_session, sso["id"], issue=world.issues["open"].id, passage=OPEN_EXCERPT)
    assert world.page is not None
    on_page = await mention(db_session, sso["id"], page=world.page.id, origin=ORIGIN_LLM, confidence=0.9)
    # An editor of issues without manage_glossary may not reject what the glossary found.
    editor = await _role(db_session, "GPG Issue editor", ["view_issues", "edit_issues", "view_wiki"])
    member = await db_session.scalar(
        select(Member).where(Member.project_id == world.project.id, Member.user_id == world.user("reader").id)
    )
    assert member is not None
    await db_session.execute(MemberRole.__table__.delete().where(MemberRole.member_id == member.id))
    db_session.add(MemberRole(member_id=member.id, role_id=editor.id))
    await db_session.commit()
    clear_role_cache(db_session)

    page = (await get(client, world, "reader", concept_url(world, sso["id"]))).text
    assert f'value="mention:{rule.id}"' not in page and f'value="mention:{on_page.id}"' not in page
    for row in (rule, on_page):
        resp = await post_form(
            client, world, "reader", concept_url(world, sso["id"], "mentions/reject/"), {"edge": f"mention:{row.id}"}
        )
        assert 'data-testid="glossary-mentions-error"' in resp.text
        await db_session.refresh(row)
        assert row.rejected_at is None
