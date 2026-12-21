"""A decision's source the editor may not open: it can be neither replaced nor cleared, through REST or the web form.

In the decision world, ``recorder`` may manage decisions but may not open the
private issue ``secret`` or the private comment ``open#2``; ``manager`` may.
The refusal is a 403 on ``source`` that never names or describes the hidden
source, and an edit that leaves the source alone still saves.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.journal import Journal
from specivo.models.provenance import ORIGIN_PERSON
from tests.factories.decision import add_decision
from tests.integration.decision_world import World, build_world, call
from tests.integration.test_decision_pages import get, page_url, post_form

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

PREFIX = "DHS"
REFUSAL = "You cannot change or clear this decision&#39;s source, because you may not open it."
NOTE = "This decision has a source you cannot open, so you cannot change or clear it."


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, PREFIX)


async def hidden_from_recorder(db: AsyncSession, world: World, kind: str = "issue") -> Decision:
    """A decision by ``manager`` whose source ``recorder`` may not open: the private issue or the private comment."""
    if kind == "issue":
        source = {"source_issue_id": world.issues["secret"].id}
    else:
        note = await db.scalar(
            select(Journal.id).where(Journal.issue_id == world.issues["open"].id, Journal.sequence == 2)
        )
        source = {"source_journal_id": note}
    made = await add_decision(
        db,
        project=world.project,
        author=world.user("manager"),
        origin=ORIGIN_PERSON,
        created_by_id=world.user("manager").id,
        title="Vendor choice",
        **source,
    )
    await db.commit()
    return made


def _url(world: World, number: int) -> str:
    return f"{world.base}{number}/"


def assert_names_nothing(world: World, resp: Response) -> None:
    for secret in (world.ref("secret"), "Secret vendor terms", f"{world.ref('open')}#2", "Pick the database"):
        assert secret not in resp.text


async def patch(client: AsyncClient, world: World, who: str, made: Decision, **body: object) -> Response:
    return await call(client, world, who, "PATCH", _url(world, made.number), json={"lock_version": 1, **body})


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["issue", "comment"])
@pytest.mark.parametrize("new_source", [None, "open"])
async def test_rest_refuses_replacing_or_clearing_a_hidden_source(
    client: AsyncClient, world: World, db_session: AsyncSession, kind: str, new_source: str | None
) -> None:
    made = await hidden_from_recorder(db_session, world, kind)
    columns = (made.source_issue_id, made.source_journal_id)
    source = world.ref(new_source) if new_source else None
    resp = await patch(client, world, "recorder", made, source=source, title="Typed title")
    assert resp.status_code == 403, resp.text
    error = resp.json()["errors"][0]
    assert error["code"] == "permission_denied" and error["field"] == "source"
    assert_names_nothing(world, resp)
    await db_session.refresh(made)
    assert (made.source_issue_id, made.source_journal_id) == columns
    assert made.title == "Vendor choice"


async def test_rest_edits_the_other_fields_and_keeps_the_hidden_source(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    made = await hidden_from_recorder(db_session, world)
    resp = await patch(client, world, "recorder", made, title="Vendor choice, revised", rationale="Cheaper")
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "Vendor choice, revised" and resp.json()["source"] is None
    await db_session.refresh(made)
    assert made.source_issue_id == world.issues["secret"].id


async def test_a_writer_who_may_open_the_source_replaces_and_clears_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    made = await hidden_from_recorder(db_session, world)
    replaced = await patch(client, world, "manager", made, source=world.ref("open"))
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["source"]["ref"] == world.ref("open")
    cleared = await patch(client, world, "manager", made, lock_version=2, source=None)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["source"] is None


async def test_a_readable_source_is_still_replaced_by_the_recorder(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    made = await add_decision(
        db_session,
        project=world.project,
        author=world.user("recorder"),
        origin=ORIGIN_PERSON,
        created_by_id=world.user("recorder").id,
        source_issue_id=world.issues["open"].id,
    )
    await db_session.commit()
    resp = await patch(client, world, "recorder", made, source=world.page_ref)
    assert resp.status_code == 200, resp.text
    assert resp.json()["source"]["ref"] == world.page_ref


# ---------------------------------------------------------------------------
# The web form
# ---------------------------------------------------------------------------


async def test_the_form_refuses_a_typed_source_under_the_field_and_keeps_the_text(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    made = await hidden_from_recorder(db_session, world)
    form = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    assert NOTE in form
    resp = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {
            "title": "Typed title",
            "statement": "Typed statement",
            "status": "accepted",
            "source": world.ref("open"),
            "lock_version": "1",
        },
    )
    assert resp.status_code == 422, resp.text
    assert 'data-testid="decision-error-source"' in resp.text and REFUSAL in resp.text
    assert 'data-testid="decision-error-form"' not in resp.text
    assert 'value="Typed title"' in resp.text and "Typed statement" in resp.text
    assert f'value="{world.ref("open")}"' in resp.text
    assert NOTE in resp.text
    for secret in (world.ref("secret"), "Secret vendor terms"):
        assert secret not in resp.text
    await db_session.refresh(made)
    assert made.title == "Vendor choice" and made.source_issue_id == world.issues["secret"].id


async def test_the_form_saves_other_fields_and_keeps_the_hidden_source(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    made = await hidden_from_recorder(db_session, world)
    resp = await post_form(
        client,
        world,
        "recorder",
        page_url(world, made.number, "edit/"),
        {"title": "Vendor choice, revised", "statement": "Revised", "status": "accepted", "lock_version": "1"},
    )
    assert resp.status_code in (200, 303), resp.text
    await db_session.refresh(made)
    assert made.title == "Vendor choice, revised"
    assert made.source_issue_id == world.issues["secret"].id


# ---------------------------------------------------------------------------
# A source gone for everyone does not lock
# ---------------------------------------------------------------------------


async def test_a_source_page_in_the_trash_can_be_replaced_and_the_form_does_not_lock_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    assert world.page is not None
    made = await add_decision(
        db_session,
        project=world.project,
        author=world.user("manager"),
        origin=ORIGIN_PERSON,
        created_by_id=world.user("manager").id,
        source_wiki_page_id=world.page.id,
    )
    world.page.deleted_at = datetime.now(UTC)
    await db_session.commit()
    form = (await get(client, world, "recorder", page_url(world, made.number, "edit/"))).text
    assert 'data-testid="decision-source-hidden"' not in form
    resp = await patch(client, world, "recorder", made, source=world.ref("open"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["source"]["ref"] == world.ref("open")
