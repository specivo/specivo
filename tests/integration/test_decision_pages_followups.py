"""Decision pages: the edit form's way out of a conflict and a 403, the "not recorded yet" read, the pickers.

Covers what the follow-ups of the decision pages changed: a refused source is
said next to its field with the typed text kept; the "Record as decision"
rows read only the decisions sourced where the links say, and count a
private comment only for a reader who may read it; the supersede picker
finds a number and leaves the current decision out; the link picker offers
wiki pages; the edit form says that a hidden source exists; a stored name
stays a name; History names only the people the reader may see.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import PermissionDeniedError
from specivo.models.decision import Decision, DecisionDecider
from specivo.models.entity_link import EntityLink
from specivo.models.journal import Journal
from specivo.models.provenance import ORIGIN_AGENT, ORIGIN_PERSON
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import decision_candidates, decision_forms, decision_pages, link_provenance
from specivo.services.acting_principal import OnBehalfOfError
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.decision import add_decision
from tests.factories.user import UserFactory
from tests.integration.decision_world import World, build_world, call
from tests.integration.meeting_world import join
from tests.integration.test_decision_pages import get, list_url, page_url, post_form

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

PREFIX = "DPF"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, PREFIX)


async def decision(db: AsyncSession, world: World, author: str = "manager", **fields: object) -> Decision:
    fields.setdefault("origin", ORIGIN_PERSON)
    fields.setdefault("created_by_id", world.user(author).id)
    made = await add_decision(db, project=world.project, author=world.user(author), **fields)
    await db.commit()
    return made


def lock_of(html: str) -> str:
    found = re.search(r'name="lock_version" value="(\d+)"', html)
    assert found is not None
    return found.group(1)


# ---------------------------------------------------------------------------
# A refusal the form had no sentence for
# ---------------------------------------------------------------------------


async def test_a_403_on_save_is_said_at_the_source_and_keeps_the_typed_text(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    made = await decision(db_session, world, title="Original")
    lock = lock_of((await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text)

    async def refuse(*_args: object, **_kwargs: object) -> Decision:
        raise OnBehalfOfError("on_behalf_of_not_permitted", "not for this source")

    monkeypatch.setattr(decision_forms._decisions, "update", refuse)
    resp = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {"title": "Typed title", "statement": "Typed statement", "status": "accepted", "lock_version": lock},
    )
    assert resp.status_code == 422, resp.text
    assert 'data-testid="decision-error-source"' in resp.text
    assert "You may not record decisions from this source." in resp.text
    assert 'value="Typed title"' in resp.text and "Typed statement" in resp.text
    await db_session.refresh(made)
    assert made.title == "Original"


async def test_a_403_on_record_leaves_no_decision_behind(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    async def refuse(*_args: object, **_kwargs: object) -> Decision:
        raise OnBehalfOfError("on_behalf_of_not_permitted", "not for this source")

    monkeypatch.setattr(decision_forms._decisions, "create", refuse)
    resp = await post_form(
        client, world, "recorder", list_url(world) + "new/", {"title": "Kept", "statement": "S", "source": "x"}
    )
    assert resp.status_code == 422
    assert "You may not record decisions from this source." in resp.text and 'value="Kept"' in resp.text
    assert await db_session.scalar(select(Decision.id).where(Decision.project_id == world.project.id)) is None


async def test_a_plain_403_on_save_is_said_for_the_whole_form(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    made = await decision(db_session, world, title="Original")
    lock = lock_of((await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text)

    async def refuse(*_args: object, **_kwargs: object) -> Decision:
        raise PermissionDeniedError("You do not have permission to manage decisions")

    monkeypatch.setattr(decision_forms._decisions, "update", refuse)
    resp = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {"title": "Typed title", "statement": "S", "status": "accepted", "lock_version": lock},
    )
    assert resp.status_code == 422
    assert 'data-testid="decision-error-form"' in resp.text
    assert 'data-testid="decision-error-source"' not in resp.text and 'value="Typed title"' in resp.text


async def test_a_conflict_keeps_an_untouched_deciders_field_at_the_saved_value(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    made = await decision(db_session, world, title="Original")
    form = (await get(client, world, "manager", page_url(world, made.number, "edit/"))).text
    lock = lock_of(form)
    base = {"statement": made.statement, "status": "accepted", "needs_implementation": "1", "lock_version": lock}
    first = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {**base, "title": "Original", "deciders": "Board of advisers", "deciders_was": ""},
    )
    assert first.status_code == 303
    clash = await post_form(
        client,
        world,
        "manager",
        page_url(world, made.number, "edit/"),
        {**base, "title": "Second", "deciders": "", "deciders_was": ""},
    )
    assert clash.status_code == 422
    shown = re.search(r'name="deciders"[^>]*value="([^"]*)"', clash.text)
    assert shown is not None and shown.group(1) == "Board of advisers"
    again = await post_form(
        client,
        world,
        "manager",
        page_url(world, made.number, "edit/"),
        {
            **base,
            "title": "Second",
            "lock_version": lock_of(clash.text),
            "deciders": "Board of advisers",
            "deciders_was": "Board of advisers",
        },
    )
    assert again.status_code == 303
    names = (
        await db_session.execute(select(DecisionDecider.name).where(DecisionDecider.decision_id == made.id))
    ).scalars()
    assert list(names) == ["Board of advisers"]


async def test_a_conflict_keeps_a_status_someone_else_set_and_a_typed_deciders_field(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    made = await decision(db_session, world, title="Original", status="accepted")
    lock = lock_of((await get(client, world, "manager", page_url(world, made.number, "edit/"))).text)
    base = {"title": "Original", "statement": made.statement, "needs_implementation": "1", "lock_version": lock}
    rejected = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {**base, "status": "rejected", "status_was": "accepted"},
    )
    assert rejected.status_code == 303
    # The stale form left the status alone but typed deciders.
    stale = {**base, "status": "accepted", "status_was": "accepted", "deciders": "Treasurer", "deciders_was": ""}
    clash = await post_form(client, world, "manager", page_url(world, made.number, "edit/"), stale)
    assert clash.status_code == 422
    assert re.search(r'<option value="rejected"\s+selected>', clash.text)
    shown = re.search(r'name="deciders"[^>]*value="([^"]*)"', clash.text)
    assert shown is not None and shown.group(1) == "Treasurer"
    status_was = re.search(r'name="status_was" value="([^"]*)"', clash.text)
    assert status_was is not None and status_was.group(1) == "rejected"
    again = await post_form(
        client,
        world,
        "manager",
        page_url(world, made.number, "edit/"),
        {**stale, "status": "rejected", "status_was": "rejected", "lock_version": lock_of(clash.text)},
    )
    assert again.status_code == 303
    await db_session.refresh(made)
    assert made.status == "rejected"
    names = (
        await db_session.execute(select(DecisionDecider.name).where(DecisionDecider.decision_id == made.id))
    ).scalars()
    assert list(names) == ["Treasurer"]


async def test_a_refused_link_target_is_said_next_to_the_field(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    made = await decision(db_session, world)

    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise OnBehalfOfError("on_behalf_of_not_permitted", "not this target")

    monkeypatch.setattr(decision_forms.decision_relations, "link", refuse)
    resp = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "links/"),
        {"link_type": "relates", "target": world.ref("open")},
    )
    assert resp.status_code == 422
    assert "You may not link decisions to this item." in resp.text


# ---------------------------------------------------------------------------
# Not recorded yet
# ---------------------------------------------------------------------------


def _decided_in(world: World) -> EntityLink:
    """``design-notes decided_in open``: the decision about the page was taken on issue ``open``."""
    assert world.page is not None
    return EntityLink(
        source_type="wiki_page",
        source_wiki_page_id=world.page.id,
        source_project_id=world.project.id,
        kind="typed_link",
        link_type="decided_in",
        target_type="issue",
        target_issue_id=world.issues["open"].id,
        target_project_id=world.project.id,
        target_ref=world.ref("open"),
        origin=ORIGIN_PERSON,
    )


async def _private_comment(db: AsyncSession, world: World) -> Journal:
    note = await db.scalar(select(Journal).where(Journal.issue_id == world.issues["open"].id, Journal.sequence == 2))
    assert note is not None and note.is_private
    return note


async def test_a_decision_in_a_private_comment_counts_only_for_readers_of_the_comment(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    db_session.add(_decided_in(world))
    note = await _private_comment(db_session, world)
    made = await decision(db_session, world, title="Page layout", source_journal_id=note.id)
    linked = await post_form(
        client,
        world,
        "manager",
        page_url(world, made.number, "links/"),
        {"link_type": "relates", "target": world.page_ref},
    )
    assert linked.status_code == 303, linked.text
    # The manager reads the private comment: the link is recorded for them.
    assert 'data-testid="decision-candidate"' not in (await get(client, world, "manager", list_url(world))).text
    # The recorder cannot: a decision they may not trace does not hide the link from them.
    assert 'data-kind="decided_in"' in (await get(client, world, "recorder", list_url(world))).text


async def test_not_recorded_yet_reads_only_the_decisions_sourced_where_the_links_say(
    world: World, db_session: AsyncSession
):
    db_session.add(_decided_in(world))
    await db_session.commit()
    recorder = world.user("recorder")
    # Each count follows a warm-up call, so the permission caches a commit empties are full for both.
    await decision_candidates.typed_link_candidates(db_session, recorder, world.project)
    with recorded_statements(db_session) as few:
        assert len(await decision_candidates.typed_link_candidates(db_session, recorder, world.project)) == 1
    for n in range(5):
        await decision(db_session, world, title=f"Elsewhere {n}", source_issue_id=world.issues["secret"].id)
    await decision_candidates.typed_link_candidates(db_session, recorder, world.project)
    with recorded_statements(db_session) as many:
        assert len(await decision_candidates.typed_link_candidates(db_session, recorder, world.project)) == 1
    assert len(many) == len(few)
    # The decisions are read by their source, not all of the project's.
    assert any("FROM decisions" in s and "source_issue_id = ANY" in s for s in many)


async def test_a_decision_at_the_place_linked_elsewhere_does_not_record_the_link(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    db_session.add(_decided_in(world))
    made = await decision(db_session, world, title="Other subject", source_issue_id=world.issues["open"].id)
    linked = await post_form(
        client,
        world,
        "manager",
        page_url(world, made.number, "links/"),
        {"link_type": "relates", "target": world.ref("secret")},
    )
    assert linked.status_code == 303, linked.text
    found = await decision_candidates.typed_link_candidates(db_session, world.user("manager"), world.project)
    assert len(found) == 1


# ---------------------------------------------------------------------------
# Pickers
# ---------------------------------------------------------------------------


async def test_the_supersede_picker_finds_a_number_and_leaves_out_the_decision_itself(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    for n in range(1, 13):
        await decision(db_session, world, title=f"Decision {n} on storage" if n != 12 else "Retention rule")
    found = await call(client, world, "reader", "GET", world.base, params={"q": "12"})
    assert found.status_code == 200
    assert [d["number"] for d in found.json()["items"]][0] == 12
    hashed = await call(client, world, "reader", "GET", world.base, params={"q": "#12"})
    assert [d["number"] for d in hashed.json()["items"]] == [12]
    left_out = await call(client, world, "reader", "GET", world.base, params={"q": "storage", "exclude": 3})
    numbers = [d["number"] for d in left_out.json()["items"]]
    assert 3 not in numbers and 4 in numbers
    named = await call(client, world, "reader", "GET", world.base, params={"q": "3", "exclude": 3})
    assert 3 not in [d["number"] for d in named.json()["items"]]
    assert (await call(client, world, "reader", "GET", world.base, params={"q": "#0"})).json()["items"] == []
    page = (await get(client, world, "recorder", page_url(world, 3))).text
    assert f"/api/v1/projects/{PREFIX}/decisions/?exclude=3" in page


async def test_the_link_picker_offers_issues_and_wiki_pages(client: AsyncClient, world: World):
    targets = f"{world.base}link-targets/"
    both = await call(client, world, "recorder", "GET", targets, params={"q": "de"})
    assert both.status_code == 200
    keys = {row["key"]: row for row in both.json()}
    assert world.page_ref in keys and keys[world.page_ref]["subject"] == "Design notes"
    assert keys[world.page_ref]["type"] == "wiki_page"
    issues = await call(client, world, "recorder", "GET", targets, params={"q": "database"})
    assert world.ref("open") in {row["key"] for row in issues.json()}
    pages_only = await call(client, world, "recorder", "GET", targets, params={"q": f"wiki:{PREFIX}/des"})
    assert [row["key"] for row in pages_only.json()] == [world.page_ref]
    whole_wiki = await call(client, world, "recorder", "GET", targets, params={"q": f"wiki:{PREFIX}"})
    assert [row["key"] for row in whole_wiki.json()] == [world.page_ref]
    other_key = await call(client, world, "recorder", "GET", targets, params={"q": f"wiki:{PREFIX}B/des"})
    assert other_key.json() == []
    assert (await call(client, world, "recorder", "GET", targets, params={"q": "de", "offset": 10})).json() == []


async def test_the_link_picker_follows_what_the_reader_may_open(client: AsyncClient, world: World):
    targets = f"{world.base}link-targets/"
    # View issues only: no wiki page is named.
    reader = (await call(client, world, "reader", "GET", targets, params={"q": "de"})).json()
    assert all(row["type"] == "issue" for row in reader)
    # View wiki only: no issue is named.
    wiki = (await call(client, world, "wiki_reader", "GET", targets, params={"q": "database"})).json()
    assert all(row["type"] == "wiki_page" for row in wiki)
    # A private issue the reader may not see is never suggested.
    secret = (await call(client, world, "recorder", "GET", targets, params={"q": "vendor"})).json()
    assert world.ref("secret") not in {row["key"] for row in secret}
    assert (await call(client, world, "outsider", "GET", targets, params={"q": "de"})).status_code == 404


async def test_the_decision_page_uses_the_link_target_picker(client: AsyncClient, world: World, db_session):
    made = await decision(db_session, world)
    page = (await get(client, world, "recorder", page_url(world, made.number))).text
    assert f"/api/v1/projects/{PREFIX}/decisions/link-targets/" in page


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------


async def test_the_edit_form_says_a_hidden_source_exists_without_naming_it(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    made = await decision(db_session, world, title="Vendor", source_issue_id=world.issues["secret"].id)
    hidden = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    assert 'data-testid="decision-source-hidden"' in hidden
    assert world.ref("secret") not in hidden and "Secret vendor terms" not in hidden
    shown = (await get(client, world, "manager", page_url(world, made.number, "edit/"))).text
    assert 'data-testid="decision-source-hidden"' not in shown
    plain = await decision(db_session, world, title="No source")
    assert 'data-testid="decision-source-hidden"' not in (
        (await get(client, world, "recorder", page_url(world, plain.number, "edit/"))).text
    )


async def test_the_new_form_shows_what_it_supersedes_as_a_field(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    old = await decision(db_session, world, title="Old storage rule")
    form = (await get(client, world, "recorder", list_url(world) + f"new/?supersedes={old.number}")).text
    field = re.search(r'<input id="sp-df-supersedes" name="supersedes"[^>]*value="([^"]*)"', form)
    assert field is not None and field.group(1) == str(old.number)
    assert 'type="hidden" name="supersedes"' not in form
    assert 'data-testid="decision-form-supersedes"' in form and "Old storage rule" in form
    made = await post_form(
        client, world, "recorder", list_url(world) + "new/", {"title": "New rule", "statement": "S", "supersedes": ""}
    )
    assert made.status_code == 303
    await db_session.refresh(old)
    assert old.status != "superseded"


async def test_a_stored_name_equal_to_a_login_stays_a_name(client: AsyncClient, world: World, db_session):
    login = world.user("reader").login
    made = await decision(db_session, world, title="Naming")
    db_session.add(DecisionDecider(decision_id=made.id, name=login, position=0))
    await db_session.commit()
    form = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    base = {"title": "Naming", "statement": made.statement, "status": "accepted", "lock_version": lock_of(form)}
    saved = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {**base, "deciders": f"{login}, Treasurer", "deciders_was": login},
    )
    assert saved.status_code == 303, saved.text
    rows = (
        await db_session.execute(
            select(DecisionDecider.user_id, DecisionDecider.name)
            .where(DecisionDecider.decision_id == made.id)
            .order_by(DecisionDecider.position)
        )
    ).all()
    assert [tuple(r) for r in rows] == [(None, login), (None, "Treasurer")]


async def test_a_quoted_login_is_kept_as_a_name(db_session: AsyncSession, world: World):
    login = world.user("reader").login
    parsed = await decision_forms.parse_deciders(db_session, world.user("recorder"), f'"{login}", {login}x, {login}')
    assert [(d.login, d.name) for d in parsed] == [(None, login), (None, f"{login}x")]


# ---------------------------------------------------------------------------
# People the reader may not see
# ---------------------------------------------------------------------------


async def _stranger_hidden_from_reader(db: AsyncSession, world: World):
    stranger = UserFactory.build(login="dpf_stranger", display_name="DPF Stranger", status="active")
    db.add(stranger)
    await db.flush()
    manager_role = await db.scalar(select(Role).where(Role.name == f"{PREFIX} Manager"))
    reader_role = await db.scalar(select(Role).where(Role.name == f"{PREFIX} Reader"))
    assert manager_role is not None and reader_role is not None
    await join(db, stranger, world.hidden, manager_role)
    reader_role.users_visibility = USERS_VISIBILITY_MEMBERS
    await db.commit()
    clear_role_cache(db)
    return stranger


async def test_history_names_only_people_the_reader_may_see(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    stranger = await _stranger_hidden_from_reader(db_session, world)
    made = await decision(db_session, world, title="Retention")
    db_session.add(
        SecurityAuditLog(
            event_type=str(AuditEvent.DECISION_UPDATED),
            user_id=stranger.id,
            resource_type="decision",
            resource_id=made.id,
            project_id=world.project.id,
            details={"changed": ["title"]},
        )
    )
    await db_session.commit()
    restricted = (await get(client, world, "reader", page_url(world, made.number))).text
    history = restricted.split('data-testid="decision-history"', 1)[1]
    assert "dpf_stranger" not in history and "DPF Stranger" not in history
    assert "a person" in history
    full = (await get(client, world, "recorder", page_url(world, made.number))).text
    assert "dpf_stranger" in full.split('data-testid="decision-history"', 1)[1]


async def test_an_agent_for_a_hidden_person_is_read_out_as_such():
    hidden = decision_pages.recorded(
        {"origin": ORIGIN_AGENT, "by": "bot", "on_behalf_of": link_provenance.HIDDEN_PERSON}
    )
    assert hidden is not None and hidden.state == decision_pages.STATE_ON_BEHALF
    assert hidden.explain == "An agent did this for a person you cannot see."
    named = decision_pages.recorded({"origin": ORIGIN_AGENT, "by": "bot", "on_behalf_of": "alex"})
    assert named is not None and named.explain == "An agent did this for a person."
    unknown = decision_pages.recorded(
        {"origin": ORIGIN_AGENT, "by": "bot", "on_behalf_of": link_provenance.UNKNOWN_PERSON}
    )
    assert unknown is not None and unknown.explain == "It is not known for whom this was done."
