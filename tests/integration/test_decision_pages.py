"""The decision log's web pages: the list, a decision's page, the form, and their writes.

The world is :mod:`tests.integration.decision_world` (prefix ``DPG``): ``recorder``
records decisions (view issues and wiki, manage decisions); ``reader`` only views
issues, ``wiki_reader`` only the wiki; ``manager`` holds every permission and alone
sees the private issue ``secret`` and the private comment ``#2``; ``outsider`` is no
member. Hidden things are checked to be absent from the whole HTML. Every write is
checked by reading the pages again, not by its status code alone. No AI provider is
configured.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.decision import Decision
from specivo.models.entity_link import EntityLink
from specivo.models.journal import Journal
from specivo.models.provenance import ORIGIN_AGENT, ORIGIN_PERSON
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from tests.factories.decision import add_decision
from tests.integration.decision_world import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Every control that writes; none may show to a reader without manage_decisions.
WRITE_CONTROLS = (
    'data-testid="decision-new"',
    'data-testid="decision-edit"',
    'data-testid="decision-supersede"',
    'data-testid="decision-link-form"',
    'data-testid="decision-link-remove"',
    'data-testid="decision-candidate-record"',
    'data-testid="issue-record-decision"',
    'data-testid="comment-record-decision"',
    'data-testid="wiki-record-decision"',
)
SECRET_SUBJECT = "Secret vendor terms"
PRIVATE_NOTE = "Vendor price is confidential"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "DPG")


def cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def get(client: AsyncClient, world: World, who: str | None, url: str) -> Response:
    jar = cookies(world.user(who)) if who is not None else {}
    return await client.get(url, cookies=jar, follow_redirects=False)


async def post_form(
    client: AsyncClient, world: World, who: str, url: str, data: Mapping[str, object] | None = None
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
        headers={"x-csrf-token": csrf},
        follow_redirects=False,
    )


def list_url(world: World, query: str = "") -> str:
    return f"/projects/{world.prefix}/decisions/" + (f"?{query}" if query else "")


def page_url(world: World, number: int, rest: str = "") -> str:
    return f"/projects/{world.prefix}/decisions/{number}/{rest}"


def listed(html: str) -> list[int]:
    return [int(n) for n in re.findall(r'data-testid="decision-row" data-number="(\d+)"', html)]


async def decision(db: AsyncSession, world: World, author: str = "manager", **fields: object) -> Decision:
    fields.setdefault("origin", ORIGIN_PERSON)
    fields.setdefault("created_by_id", world.user(author).id)
    made = await add_decision(db, project=world.project, author=world.user(author), **fields)
    await db.commit()
    return made


# ---------------------------------------------------------------------------
# Who may open what
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["recorder", "manager", "reader", "wiki_reader"])
async def test_readers_open_the_list_and_the_page(client: AsyncClient, world: World, db_session, who):
    made = await decision(db_session, world, title="Use PostgreSQL")
    for url in (list_url(world), page_url(world, made.number)):
        resp = await get(client, world, who, url)
        assert resp.status_code == 200, (url, resp.status_code)
        assert "Use PostgreSQL" in resp.text
        assert resp.headers["cache-control"] == "private, no-store"


async def test_a_non_member_gets_404_and_anonymous_is_sent_to_sign_in(client: AsyncClient, world, db_session):
    made = await decision(db_session, world)
    for url in (list_url(world), page_url(world, made.number), list_url(world, "") + "new/"):
        assert (await get(client, world, "outsider", url)).status_code == 404
        anonymous = await get(client, world, None, url)
        assert anonymous.status_code in (302, 303), url
        assert "login" in anonymous.headers["location"]


async def test_a_missing_number_is_404(client: AsyncClient, world):
    assert (await get(client, world, "recorder", page_url(world, 99))).status_code == 404


@pytest.mark.parametrize("who", ["reader", "wiki_reader"])
async def test_readers_without_manage_decisions_see_no_write_control(client: AsyncClient, world, db_session, who):
    made = await decision(db_session, world)
    page = world.ref("open") if who == "reader" else None
    urls = [list_url(world), page_url(world, made.number)]
    if page:
        urls.append(f"/issue/{page}/")
    else:
        urls.append(f"/projects/{world.prefix}/wiki/design-notes/")
    for url in urls:
        html = (await get(client, world, who, url)).text
        for control in WRITE_CONTROLS:
            assert control not in html, (url, control)
    assert (await get(client, world, who, list_url(world) + "new/")).status_code == 403
    assert (await get(client, world, who, page_url(world, made.number, "edit/"))).status_code == 403
    refused = await post_form(client, world, who, list_url(world) + "new/", {"title": "T", "statement": "S"})
    assert refused.status_code == 403
    sup = await post_form(client, world, who, page_url(world, made.number, "supersede/"), {"by": "1"})
    assert sup.status_code == 403


async def test_managers_get_the_write_controls(client: AsyncClient, world, db_session):
    made = await decision(db_session, world)
    html = (await get(client, world, "recorder", page_url(world, made.number))).text
    for control in (
        'data-testid="decision-edit"',
        'data-testid="decision-supersede"',
        'data-testid="decision-link-form"',
    ):
        assert control in html
    issue_html = (await get(client, world, "recorder", f"/issue/{world.ref('open')}/")).text
    assert 'data-testid="issue-record-decision"' in issue_html
    assert 'data-testid="comment-record-decision"' in issue_html
    wiki_html = (await get(client, world, "recorder", f"/projects/{world.prefix}/wiki/design-notes/")).text
    assert 'data-testid="wiki-record-decision"' in wiki_html


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


async def test_record_from_an_issue_shows_the_source_and_the_issue_lists_it(client: AsyncClient, world):
    form = (await get(client, world, "recorder", list_url(world) + f"new/?source={world.ref('open')}")).text
    assert f'value="{world.ref("open")}"' in form
    assert "Pick the database" in form
    resp = await post_form(
        client,
        world,
        "recorder",
        list_url(world) + "new/",
        {
            "title": "Use PostgreSQL",
            "statement": "One shared server.",
            "source": world.ref("open"),
            "status": "accepted",
        },
    )
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"].endswith("/decisions/1/?notice=created")
    page = (await get(client, world, "recorder", page_url(world, 1))).text
    source = re.search(r'data-testid="decision-source">(.*?)</div>', page, re.S)
    assert source is not None and world.ref("open") in source.group(1)
    # Recorded through the browser: the person who signed in, not "someone not known".
    assert f"Recorded by {world.user('recorder').login}<" in page
    assert 'data-recorded-state="person"' in page
    issue = (await get(client, world, "reader", f"/issue/{world.ref('open')}/")).text
    block = re.search(r'data-testid="item-decisions".*?</section>', issue, re.S)
    assert block is not None and "Use PostgreSQL" in block.group(0)


async def test_record_from_a_comment_keeps_the_comment_as_source(client: AsyncClient, world):
    ref = f"{world.ref('open')}#1"
    resp = await post_form(
        client,
        world,
        "recorder",
        list_url(world) + "new/",
        {"title": "Weekly sync", "statement": "Fridays.", "source": ref},
    )
    assert resp.status_code == 303
    page = (await get(client, world, "reader", page_url(world, 1))).text
    assert ref in page
    assert "#journal-" in page


async def test_a_private_source_warns_that_the_statement_is_visible(client: AsyncClient, world):
    warned = (await get(client, world, "manager", list_url(world) + f"new/?source={world.ref('secret')}")).text
    assert 'data-testid="decision-private-warning"' in warned
    plain = (await get(client, world, "manager", list_url(world) + f"new/?source={world.ref('open')}")).text
    assert 'data-testid="decision-private-warning"' not in plain


async def test_a_validation_error_is_shown_inline_and_keeps_the_text(client: AsyncClient, world, db_session):
    resp = await post_form(
        client,
        world,
        "recorder",
        list_url(world) + "new/",
        {"title": "", "statement": "Keep this careful wording", "decided_on": "yesterday", "rationale": "Because"},
    )
    assert resp.status_code == 422
    assert 'data-testid="decision-error-title"' in resp.text
    assert 'data-testid="decision-error-decided_on"' in resp.text
    assert "Keep this careful wording" in resp.text and "Because" in resp.text
    assert 'aria-invalid="true"' in resp.text
    assert await db_session.scalar(select(Decision.id).where(Decision.project_id == world.project.id)) is None


async def test_a_source_the_writer_cannot_open_is_refused_like_a_missing_one(client: AsyncClient, world, db_session):
    issue = world.issues["open"]
    note = Journal(
        issue_id=issue.id,
        project_id=issue.project_id,
        user_id=world.user("manager").id,
        sequence=71,
        notes=SECRET_SUBJECT,
        is_private=True,
    )
    db_session.add(note)
    await db_session.flush()
    comments = (f"{world.ref('open')}#71", f"{world.ref('open')}#999")
    for ref in (world.ref("secret"), f"{world.prefix}-999", *comments):
        form = {"title": "T", "statement": "Keep this wording", "source": ref}
        resp = await post_form(client, world, "recorder", list_url(world) + "new/", form)
        assert resp.status_code == 422
        assert "Keep this wording" in resp.text
        assert 'data-testid="decision-error-source"' in resp.text
        assert SECRET_SUBJECT not in resp.text
    assert await db_session.scalar(select(Decision.id).where(Decision.project_id == world.project.id)) is None


async def test_deciders_are_logins_or_names(client: AsyncClient, world):
    login = world.user("reader").login
    resp = await post_form(
        client,
        world,
        "recorder",
        list_url(world) + "new/",
        {"title": "T", "statement": "S", "deciders": f"{login}, Board of advisers"},
    )
    assert resp.status_code == 303
    page = (await get(client, world, "recorder", page_url(world, 1))).text
    deciders = re.search(r'data-testid="decision-deciders">(.*?)</span>', page, re.S)
    assert deciders is not None
    assert "DPG reader" in deciders.group(1) and "Board of advisers" in deciders.group(1)


# ---------------------------------------------------------------------------
# What a reader may not see
# ---------------------------------------------------------------------------


async def test_a_hidden_source_leaves_no_trace(client: AsyncClient, world, db_session):
    secret = await decision(db_session, world, title="Vendor terms", source_issue_id=world.issues["secret"].id)
    for who in ("reader", "recorder"):
        for url in (list_url(world), page_url(world, secret.number)):
            html = (await get(client, world, who, url)).text
            assert "Vendor terms" in html
            assert world.ref("secret") not in html, (who, url)
            assert SECRET_SUBJECT not in html
            assert 'data-testid="decision-source"' not in html
    shown = (await get(client, world, "manager", page_url(world, secret.number))).text
    assert world.ref("secret") in shown and SECRET_SUBJECT in shown


async def test_a_private_comment_source_is_hidden(client: AsyncClient, world, db_session):

    journal_id = await db_session.scalar(
        select(Journal.id).where(Journal.issue_id == world.issues["open"].id, Journal.sequence == 2)
    )
    made = await decision(db_session, world, title="Price cap", source_journal_id=journal_id)
    html = (await get(client, world, "recorder", page_url(world, made.number))).text
    assert f"{world.ref('open')}#2" not in html
    assert 'data-testid="decision-source"' not in html
    assert PRIVATE_NOTE not in html


async def test_markdown_in_the_statement_is_sanitised(client: AsyncClient, world, db_session):
    made = await decision(
        db_session,
        world,
        statement="**Bold** move <script>alert('x')</script> <img src=x onerror=alert(1)>",
        rationale="<iframe src='https://example.com'></iframe>",
    )
    html = (await get(client, world, "reader", page_url(world, made.number))).text
    statement = re.search(r'data-testid="decision-statement">(.*?)</div>', html, re.S)
    assert statement is not None
    assert "<strong>Bold</strong>" in statement.group(1)
    assert "<script" not in statement.group(1)
    assert "onerror" not in statement.group(1)
    assert "<iframe" not in html


# ---------------------------------------------------------------------------
# Who recorded it
# ---------------------------------------------------------------------------


async def test_the_three_recorded_states_are_told_apart(client: AsyncClient, world, db_session):
    agent = world.user("agent_for_recorder")
    loner = world.user("loner")
    person = await decision(db_session, world, author="recorder", title="By a person")
    for_person = await decision(
        db_session,
        world,
        author="agent_for_recorder",
        title="For a person",
        origin=ORIGIN_AGENT,
        created_by_id=agent.id,
        created_on_behalf_of_id=world.user("recorder").id,
    )
    autonomous = await decision(
        db_session,
        world,
        author="loner",
        title="On its own",
        origin=ORIGIN_AGENT,
        created_by_id=loner.id,
        created_autonomous=True,
    )
    unknown = await decision(
        db_session, world, author="loner", title="Nobody knows", origin=ORIGIN_AGENT, created_by_id=loner.id
    )
    expected = {
        person.number: ("person", f"Recorded by {world.user('recorder').login}"),
        for_person.number: ("on_behalf", f"Recorded by {agent.login} on behalf of {world.user('recorder').login}"),
        autonomous.number: ("autonomous", f"Recorded by {loner.login} (autonomous)"),
        unknown.number: ("unknown", f"Recorded by {loner.login}, on behalf of: unknown"),
    }
    listing = (await get(client, world, "manager", list_url(world))).text
    explained = set()
    for number, (state, text) in expected.items():
        page = (await get(client, world, "manager", page_url(world, number))).text
        line = re.search(
            r'data-testid="decision-recorded" data-recorded-state="(\w+)">(.*?)</span>\s*</span>', page, re.S
        )
        assert line is not None, number
        assert line.group(1) == state
        assert text in line.group(2)
        hidden = re.search(r"sp-visually-hidden\">\. ([^<]+)", line.group(2))
        assert hidden is not None, line.group(0)
        explained.add(hidden.group(1))
        row = re.search(rf'data-number="{number}">.*?data-recorded-state="(\w+)"', listing, re.S)
        assert row is not None and row.group(1) == state
    # Each state has its own screen-reader sentence.
    assert len(explained) == 4


# ---------------------------------------------------------------------------
# Superseding, links, editing
# ---------------------------------------------------------------------------


async def test_supersede_updates_both_pages_and_the_current_filter(client: AsyncClient, world, db_session):
    old = await decision(db_session, world, title="Use MySQL")
    new = await decision(db_session, world, title="Use PostgreSQL")
    resp = await post_form(
        client, world, "recorder", page_url(world, old.number, "supersede/"), {"by": f"#{new.number}"}
    )
    assert resp.status_code == 303, resp.text
    old_page = (await get(client, world, "reader", page_url(world, old.number))).text
    assert 'data-testid="decision-superseded-by"' in old_page and "Use PostgreSQL" in old_page
    assert 'data-status="superseded"' in old_page
    new_page = (await get(client, world, "reader", page_url(world, new.number))).text
    supersedes = re.search(r'data-testid="decision-supersedes">(.*?)</div>', new_page, re.S)
    assert supersedes is not None and "Use MySQL" in supersedes.group(1)
    assert listed((await get(client, world, "reader", list_url(world))).text) == [new.number]
    assert listed((await get(client, world, "reader", list_url(world, "status=all"))).text) == [new.number, old.number]
    assert listed((await get(client, world, "reader", list_url(world, "status=superseded"))).text) == [old.number]


async def test_supersede_refusals_are_said_on_the_page(client: AsyncClient, world, db_session):
    one = await decision(db_session, world)
    for by, words in (("", "Pick a decision"), (str(one.number), "cannot supersede itself"), ("77", "no decision")):
        resp = await post_form(client, world, "recorder", page_url(world, one.number, "supersede/"), {"by": by})
        assert resp.status_code == 422
        assert 'data-testid="decision-error-by"' in resp.text
        assert words in resp.text


async def test_record_a_new_decision_that_supersedes(client: AsyncClient, world, db_session):
    old = await decision(db_session, world, title="Use MySQL")
    resp = await post_form(
        client,
        world,
        "recorder",
        list_url(world) + "new/",
        {"title": "Use PostgreSQL", "statement": "Move.", "supersedes": str(old.number)},
    )
    assert resp.status_code == 303
    old_page = (await get(client, world, "recorder", page_url(world, old.number))).text
    assert "Use PostgreSQL" in old_page and 'data-status="superseded"' in old_page


async def test_link_an_implementing_issue_and_remove_it(client: AsyncClient, world, db_session):
    made = await decision(db_session, world)
    resp = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "links/"),
        {"link_type": "implemented_by", "target": world.ref("open")},
    )
    assert resp.status_code == 303
    page = (await get(client, world, "reader", page_url(world, made.number))).text
    link = re.search(
        rf'data-testid="decision-link" data-link-type="implemented_by" data-ref="{world.ref("open")}"', page
    )
    assert link is not None
    assert 'data-testid="decision-link-status"' in page
    assert f"Added by {world.user('recorder').login}" in page
    refused = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "links/"),
        {"link_type": "implemented_by", "target": world.ref("secret")},
    )
    assert refused.status_code == 422 and SECRET_SUBJECT not in refused.text
    assert 'data-testid="decision-error-target"' in refused.text
    link_id = re.search(
        r"links/(\d+)/remove/", (await get(client, world, "recorder", page_url(world, made.number))).text
    )
    assert link_id is not None
    removed = await post_form(
        client, world, "recorder", page_url(world, made.number, f"links/{link_id.group(1)}/remove/")
    )
    assert removed.status_code == 303
    assert (
        'data-testid="decision-link"' not in (await get(client, world, "recorder", page_url(world, made.number))).text
    )


async def test_two_people_editing_get_the_lock_conflict(client: AsyncClient, world, db_session):
    made = await decision(db_session, world, title="Original")
    first = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    second = (await get(client, world, "manager", page_url(world, made.number, "edit/"))).text
    lock = re.search(r'name="lock_version" value="(\d+)"', first)
    assert lock is not None and f'name="lock_version" value="{lock.group(1)}"' in second
    fields = {
        "statement": made.statement,
        "status": "accepted",
        "lock_version": lock.group(1),
        "needs_implementation": "1",
    }
    saved = await post_form(
        client, world, "recorder", page_url(world, made.number, "edit/"), {**fields, "title": "First edit"}
    )
    assert saved.status_code == 303
    clash = await post_form(
        client, world, "manager", page_url(world, made.number, "edit/"), {**fields, "title": "Second edit"}
    )
    assert clash.status_code == 422
    assert 'data-testid="decision-error-form"' in clash.text
    assert "Someone else saved this decision" in clash.text
    assert 'data-testid="decision-conflict-saved"' in clash.text
    assert 'value="Second edit"' in clash.text
    page = (await get(client, world, "reader", page_url(world, made.number))).text
    assert "First edit" in page and "Second edit" not in page
    # The form came back with the saved version's lock, so saving it again is no dead end.
    fresh = re.search(r'name="lock_version" value="(\d+)"', clash.text)
    assert fresh is not None and fresh.group(1) != lock.group(1)
    again = await post_form(
        client,
        world,
        "manager",
        page_url(world, made.number, "edit/"),
        {**fields, "title": "Second edit", "lock_version": fresh.group(1)},
    )
    assert again.status_code == 303, again.text
    page = (await get(client, world, "reader", page_url(world, made.number))).text
    assert "Second edit" in page


async def test_an_edit_keeps_a_source_the_editor_cannot_see(client: AsyncClient, world, db_session):
    made = await decision(db_session, world, title="Vendor terms", source_issue_id=world.issues["secret"].id)
    form = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    lock = re.search(r'name="lock_version" value="(\d+)"', form)
    assert lock is not None and world.ref("secret") not in form
    saved = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {
            "title": "Vendor terms v2",
            "statement": "S",
            "status": "accepted",
            "lock_version": lock.group(1),
            "source": "",
            "source_was": "",
        },
    )
    assert saved.status_code == 303
    await db_session.refresh(made)
    assert made.source_issue_id == world.issues["secret"].id
    history = (await get(client, world, "manager", page_url(world, made.number))).text
    assert 'data-testid="decision-history-row"' in history


# ---------------------------------------------------------------------------
# Record as decision
# ---------------------------------------------------------------------------


async def test_decided_in_links_without_a_record_are_offered(client: AsyncClient, world, db_session):
    page = world.page
    assert page is not None
    db_session.add(
        EntityLink(
            source_type="wiki_page",
            source_wiki_page_id=page.id,
            source_project_id=world.project.id,
            kind="typed_link",
            link_type="decided_in",
            target_type="issue",
            target_issue_id=world.issues["open"].id,
            target_project_id=world.project.id,
            target_ref=world.ref("open"),
            origin=ORIGIN_PERSON,
        )
    )
    await db_session.commit()
    html = (await get(client, world, "recorder", list_url(world))).text
    row = re.search(r'data-testid="decision-candidate" data-kind="decided_in">(.*?)</li>', html, re.S)
    assert row is not None
    assert 'data-kind="concept"' not in html  # no extraction, no AI
    record_url = re.search(r'href="([^"]+)" data-testid="decision-candidate-record"', row.group(1))
    assert record_url is not None
    assert 'data-testid="decision-candidates"' not in (await get(client, world, "reader", list_url(world))).text
    form = (await get(client, world, "recorder", record_url.group(1).replace("&amp;", "&"))).text
    assert 'data-testid="decision-form-relates"' in form
    source = re.search(r'name="source" class="form-input" maxlength="512" value="([^"]*)"', form)
    relates = re.search(r'name="relates" value="([^"]*)"', form)
    assert source is not None and relates is not None
    made = await post_form(
        client,
        world,
        "recorder",
        list_url(world) + "new/",
        {"title": "Design notes decision", "statement": "S", "source": source.group(1), "relates": relates.group(1)},
    )
    assert made.status_code == 303, made.text
    assert 'data-testid="decision-candidate"' not in (await get(client, world, "recorder", list_url(world))).text


# ---------------------------------------------------------------------------
# Review fixes
# ---------------------------------------------------------------------------


async def test_who_recorded_follows_the_user_directory(client: AsyncClient, world, db_session):
    """A recorder the reader's directory hides is "a person", in the header and the list."""
    from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
    from specivo.services.permission_service import clear_role_cache
    from tests.factories.user import UserFactory
    from tests.integration.meeting_world import join

    stranger = UserFactory.build(login="dpg_stranger", display_name="DPG Stranger", status="active")
    db_session.add(stranger)
    await db_session.flush()
    manager_role = await db_session.scalar(select(Role).where(Role.name == "DPG Manager"))
    reader_role = await db_session.scalar(select(Role).where(Role.name == "DPG Reader"))
    assert manager_role is not None and reader_role is not None
    await join(db_session, stranger, world.hidden, manager_role)
    reader_role.users_visibility = USERS_VISIBILITY_MEMBERS
    await db_session.commit()
    clear_role_cache(db_session)
    made = await add_decision(
        db_session, project=world.project, author=stranger, origin=ORIGIN_PERSON, created_by_id=stranger.id
    )
    await db_session.commit()
    for url in (list_url(world), page_url(world, made.number)):
        html = (await get(client, world, "reader", url)).text
        assert "dpg_stranger" not in html and "DPG Stranger" not in html
        assert "Recorded by a person<" in html
    # A member whose roles see every user is shown the name.
    assert "Recorded by dpg_stranger<" in (await get(client, world, "recorder", page_url(world, made.number))).text


async def test_an_unknown_link_type_is_refused_on_the_form(client: AsyncClient, world, db_session):
    made = await decision(db_session, world)
    for link_type in ("bogus", ""):
        resp = await post_form(
            client,
            world,
            "recorder",
            page_url(world, made.number, "links/"),
            {"link_type": link_type, "target": world.ref("open")},
        )
        assert resp.status_code == 422, resp.text
        assert "Pick how to link it." in resp.text
    assert (
        'data-testid="decision-link"' not in (await get(client, world, "recorder", page_url(world, made.number))).text
    )


async def test_a_refused_related_link_is_shown_and_the_decision_can_be_saved_without_it(client: AsyncClient, world):
    fields = {"title": "Vendor terms", "statement": "S.", "relates": world.ref("secret")}
    refused = await post_form(client, world, "recorder", list_url(world) + "new/", fields)
    assert refused.status_code == 422
    assert 'data-testid="decision-error-relates"' in refused.text
    assert SECRET_SUBJECT not in refused.text
    assert 'name="relates"' not in refused.text
    saved = await post_form(client, world, "recorder", list_url(world) + "new/", {**fields, "relates": ""})
    assert saved.status_code == 303
    assert "Vendor terms" in (await get(client, world, "recorder", page_url(world, 1))).text


async def test_a_private_related_issue_warns_on_the_form(client: AsyncClient, world):
    form = (await get(client, world, "manager", list_url(world) + f"new/?relates={world.ref('secret')}")).text
    assert 'data-testid="decision-related-private-warning"' in form


async def test_an_edit_from_the_browser_does_not_count_line_breaks_as_a_change(client: AsyncClient, world, db_session):
    made = await decision(db_session, world, statement="First line.\nSecond line.", rationale="One.\nTwo.")
    form = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    lock = re.search(r'name="lock_version" value="(\d+)"', form)
    assert lock is not None
    saved = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {
            "title": made.title,
            "statement": "First line.\r\nSecond line.",
            "rationale": "One.\r\nTwo.",
            "status": "proposed",
            "lock_version": lock.group(1),
            "needs_implementation": "1",
        },
    )
    assert saved.status_code == 303
    await db_session.refresh(made)
    assert made.statement == "First line.\nSecond line." and made.status == "proposed"
    history = (await get(client, world, "recorder", page_url(world, made.number))).text
    assert "statement" not in re.sub(r"<[^>]+>", " ", history.split('data-testid="decision-history"', 1)[1]).lower()


async def test_a_name_with_a_comma_survives_an_edit_of_the_deciders(client: AsyncClient, world, db_session):
    made = await decision(db_session, world, title="Budget")
    form = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    lock = re.search(r'name="lock_version" value="(\d+)"', form)
    assert lock is not None
    base = {"title": "Budget", "statement": made.statement, "status": "accepted", "needs_implementation": "1"}
    first = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {**base, "lock_version": lock.group(1), "deciders": '"Smith, J.", Board of advisers'},
    )
    assert first.status_code == 303
    form = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    shown = re.search(r'name="deciders"[^>]*value="([^"]*)"', form)
    lock = re.search(r'name="lock_version" value="(\d+)"', form)
    assert shown is not None and lock is not None
    deciders = shown.group(1).replace("&#34;", '"').replace("&quot;", '"')
    assert deciders == '"Smith, J.", Board of advisers'
    again = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {**base, "lock_version": lock.group(1), "deciders": deciders + ", Treasurer", "deciders_was": deciders},
    )
    assert again.status_code == 303
    page = (await get(client, world, "reader", page_url(world, made.number))).text
    listed = re.search(r'data-testid="decision-deciders">(.*?)</span>', page, re.S)
    assert listed is not None and "Smith, J., Board of advisers, Treasurer" in listed.group(1)
