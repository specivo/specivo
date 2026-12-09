"""Skips and overrides of generated occurrences over REST: who may see the issue, and what an override may hold.

World: ``on_behalf_recurring_world``. The pattern's first issue is generated as
``alex`` and made private, so ``sam`` (manages recurring tasks, default issue
visibility) and the agents (their own roles, default visibility) cannot see it
while ``alex`` (its author) can. A caller who cannot see the issue gets the
skip or override recorded, the issue left alone and no issue id back; one who
can see it acts on it as before.

Every field of an override payload is checked when it is saved: an invalid one
is 422 and nothing is stored.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.metadata_schema import MetadataSchema
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.role import Role
from specivo.services.auth_service import _make_access_token
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.lookups import PriorityFactory
from tests.factories.user import UserFactory
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    World,
    build_world,
    exceptions_of,
    issues_of,
    stored_pattern,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ORV")


async def _send(client: AsyncClient, w: World, who: str, path: str, body: Any) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    url = f"/api/v1/projects/{w.home.key}/recurring-patterns/{w.pattern_id}/{path}/"
    return await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})


async def _generated(db: AsyncSession, w: World, *, private: bool) -> Issue:
    """Generate the pattern's issue at :data:`DTSTART` (as ``alex``), private when asked."""
    pattern = await stored_pattern(db, w.pattern_id)
    assert pattern is not None
    await RecurringPatternService().materialize(db, pattern, DTSTART)
    issue = (await issues_of(db, w.pattern_id))[0]
    assert issue.original_occurrence_at == DTSTART and issue.author_id == w.user("alex").id
    issue.is_private = private
    issue.issue_metadata = {"team": "ops"}
    await db.commit()
    return issue


async def _issue(db: AsyncSession, w: World) -> Issue | None:
    """The pattern's issue at :data:`DTSTART`, if any (generation may make the next day's too)."""
    issues = [i for i in await issues_of(db, w.pattern_id) if i.original_occurrence_at == DTSTART]
    return issues[0] if issues else None


def _skip() -> dict[str, Any]:
    return {"occurrence_at": DTSTART.isoformat()}


def _override(**payload: Any) -> dict[str, Any]:
    return {"occurrence_at": DTSTART.isoformat(), "payload": payload}


# ---------------------------------------------------------------------------
# A caller who cannot see the generated issue
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["sam", "for_alex", "loner"])
async def test_skip_of_an_issue_the_caller_cannot_see_leaves_it(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    """``for_alex``: its person sees the issue, the agent's own roles do not."""
    w = world
    issue = await _generated(db_session, w, private=True)
    resp = await _send(client, w, who, "skip", _skip())
    assert resp.status_code == 200, resp.text
    assert resp.json()["materialized_issue_id"] is None
    kept = await _issue(db_session, w)
    assert kept is not None and kept.id == issue.id
    assert [e.kind for e in await exceptions_of(db_session, w.pattern_id)] == ["skip"]


@pytest.mark.parametrize("who", ["sam", "for_alex", "loner"])
async def test_override_of_an_issue_the_caller_cannot_see_leaves_it(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    issue = await _generated(db_session, w, private=True)
    resp = await _send(client, w, who, "override", _override(subject="Changed"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["materialized_issue_id"] is None
    kept = await _issue(db_session, w)
    assert kept is not None and kept.id == issue.id and kept.subject == issue.subject
    [exc] = await exceptions_of(db_session, w.pattern_id)
    assert (exc.kind, exc.override_payload, exc.materialized_issue_id) == ("override", {"subject": "Changed"}, None)


async def test_a_skip_over_an_earlier_override_does_not_return_the_issue_id(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The row keeps the link an earlier override made; the response does not show it."""
    w = world
    issue = await _generated(db_session, w, private=True)
    resp = await _send(client, w, "alex", "override", _override(subject="Seen"))
    assert resp.status_code == 200 and resp.json()["materialized_issue_id"] == issue.id, resp.text
    resp = await _send(client, w, "sam", "skip", _skip())
    assert resp.status_code == 200, resp.text
    assert resp.json()["materialized_issue_id"] is None
    kept = await _issue(db_session, w)
    assert kept is not None and kept.subject == "Seen"


# ---------------------------------------------------------------------------
# A caller who can see it: as before
# ---------------------------------------------------------------------------


async def test_skip_by_a_caller_who_sees_the_issue_removes_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _generated(db_session, w, private=True)
    resp = await _send(client, w, "alex", "skip", _skip())
    assert resp.status_code == 200, resp.text
    assert issue.id not in [i.id for i in await issues_of(db_session, w.pattern_id)]


@pytest.mark.parametrize("who", ["sam", "loner"])
async def test_a_public_issue_is_acted_on(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    issue = await _generated(db_session, w, private=False)
    resp = await _send(client, w, who, "override", _override(subject="Public change", metadata={"area": "web"}))
    assert resp.status_code == 200, resp.text
    assert resp.json()["materialized_issue_id"] == issue.id
    changed = await _issue(db_session, w)
    assert changed is not None and changed.subject == "Public change"
    # The override's metadata merges over the issue's, as at generation.
    assert changed.issue_metadata == {"team": "ops", "area": "web"}


async def test_own_visibility_counts_an_issue_made_for_the_caller(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Under ``own`` visibility a manager sees only issues that are theirs, made for them included.

    The pattern itself is hers (its default assignee): under ``own`` she sees only her own patterns.
    """
    w = world
    role = Role(
        name="ORV Own planner",
        permissions=["view_issues", "add_issues", "edit_issues", "delete_issues", "manage_recurring_tasks"],
        builtin=0,
        issues_visibility="own",
    )
    olga = UserFactory.build(login="orv_olga", status="active")
    db_session.add_all([role, olga])
    await db_session.flush()
    member = Member(user_id=olga.id, project_id=w.home.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.commit()
    clear_role_cache(db_session)
    w.users["olga"] = olga

    issue = await _generated(db_session, w, private=False)
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    pattern.template_assigned_to_id = olga.id
    await db_session.commit()
    resp = await _send(client, w, "olga", "override", _override(subject="Not hers"))
    assert resp.status_code == 200 and resp.json()["materialized_issue_id"] is None, resp.text
    kept = await _issue(db_session, w)
    assert kept is not None and kept.subject == issue.subject

    kept.on_behalf_of_id = olga.id
    await db_session.commit()
    resp = await _send(client, w, "olga", "override", _override(subject="Hers"))
    assert resp.status_code == 200 and resp.json()["materialized_issue_id"] == issue.id, resp.text
    changed = await _issue(db_session, w)
    assert changed is not None and changed.subject == "Hers"


# ---------------------------------------------------------------------------
# The payload is checked when it is saved
# ---------------------------------------------------------------------------


async def _inactive_priority(db: AsyncSession) -> int:
    priority = PriorityFactory.build(name="ORV Retired", position=9, active=False)
    db.add(priority)
    await db.commit()
    return int(priority.id)


async def _schema(db: AsyncSession, w: World) -> None:
    db.add(
        MetadataSchema(
            project_id=w.home.id,
            tracker_id=None,
            name="ORV fields",
            schema_definition={
                "type": "object",
                "properties": {"severity": {"type": "string", "enum": ["low", "high"]}},
            },
        )
    )
    await db.commit()


_INVALID: dict[str, dict[str, Any]] = {
    "unknown_priority": {"priority_id": 987_654_321},
    "blank_subject": {"subject": "   "},
    "empty_subject": {"subject": ""},
    "null_subject": {"subject": None},
    "long_subject": {"subject": "x" * 1025},
    "long_description": {"description": "x" * (MAX_MARKDOWN_CHARS + 1)},
    "negative_estimate": {"estimated_hours": -1},
    "huge_estimate": {"estimated_hours": 10**9},
    "text_estimate": {"estimated_hours": "soon"},
    "metadata_not_an_object": {"metadata": ["a"]},
    "unknown_field": {"status_id": 1},
    "assignee_not_a_number": {"assigned_to_id": "alex"},
    "null_description": {"description": None},
    "null_assignee": {"assigned_to_id": None},
    "null_priority": {"priority_id": None},
    "null_estimate": {"estimated_hours": None},
    "null_metadata": {"metadata": None},
}


@pytest.mark.parametrize("case", sorted(_INVALID))
async def test_an_invalid_override_field_is_refused_and_nothing_stored(
    client: AsyncClient, db_session: AsyncSession, world: World, case: str
) -> None:
    w = world
    resp = await _send(client, w, "alex", "override", _override(**_INVALID[case]))
    assert resp.status_code == 422, resp.text
    assert await exceptions_of(db_session, w.pattern_id) == []


async def test_an_inactive_priority_is_refused(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    resp = await _send(client, w, "alex", "override", _override(priority_id=await _inactive_priority(db_session)))
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "priority_id"
    assert await exceptions_of(db_session, w.pattern_id) == []


async def test_metadata_is_checked_against_the_project_schemas(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _schema(db_session, w)
    resp = await _send(client, w, "alex", "override", _override(metadata={"severity": "urgent"}))
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "metadata.severity"
    assert await exceptions_of(db_session, w.pattern_id) == []

    resp = await _send(client, w, "alex", "override", _override(metadata={"severity": "high"}))
    assert resp.status_code == 200, resp.text


async def test_an_invalid_payload_leaves_a_generated_issue_and_the_pattern_alone(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _generated(db_session, w, private=False)
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    writer = pattern.last_written_by_id
    resp = await _send(client, w, "sam", "override", _override(subject="Changed", priority_id=987_654_321))
    assert resp.status_code == 422, resp.text
    kept = await _issue(db_session, w)
    assert kept is not None and kept.subject == issue.subject
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None and stored.last_written_by_id == writer
    assert await exceptions_of(db_session, w.pattern_id) == []


async def test_a_valid_payload_is_stored_as_sent_and_used_at_generation(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    priority = PriorityFactory.build(name="ORV High", position=2)
    db_session.add(priority)
    await db_session.commit()
    payload = {
        "subject": "  Quarterly close  ",
        "description": "Bring the numbers",
        "priority_id": priority.id,
        "estimated_hours": 2.5,
        "metadata": {"team": "finance"},
    }
    resp = await _send(client, w, "alex", "override", _override(**payload))
    assert resp.status_code == 200, resp.text
    [exc] = await exceptions_of(db_session, w.pattern_id)
    assert exc.override_payload == {**payload, "subject": "Quarterly close", "estimated_hours": "2.5"}

    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await RecurringPatternService().materialize(db_session, pattern, DTSTART)
    await db_session.commit()
    issue = await _issue(db_session, w)
    assert issue is not None
    assert (issue.subject, issue.priority_id, issue.estimated_hours) == ("Quarterly close", priority.id, Decimal("2.5"))
    assert issue.issue_metadata == {"team": "finance"}


async def test_an_override_of_a_generated_issue_applies_the_estimate(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _generated(db_session, w, private=False)
    resp = await _send(client, w, "alex", "override", _override(estimated_hours=3.25, description="Now"))
    assert resp.status_code == 200, resp.text
    changed = await _issue(db_session, w)
    assert changed is not None and changed.id == issue.id
    assert (changed.estimated_hours, changed.description) == (Decimal("3.25"), "Now")


async def test_a_skip_that_keeps_a_seen_issue_returns_its_id(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A touched issue stays; the caller who sees it gets its id, and the skip is linked to it."""
    w = world
    issue = await _generated(db_session, w, private=False)
    issue.done_ratio = 50
    await db_session.commit()
    resp = await _send(client, w, "sam", "skip", _skip())
    assert resp.status_code == 200, resp.text
    assert resp.json()["materialized_issue_id"] == issue.id
    [exc] = await exceptions_of(db_session, w.pattern_id)
    assert (exc.kind, exc.materialized_issue_id) == ("skip", issue.id)


async def test_an_agent_that_sees_an_issue_its_person_cannot_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent's own roles see the issue (assigned to it); its person's do not: 403, nothing stored."""
    w = world
    issue = await _generated(db_session, w, private=True)
    issue.assigned_to_id = w.user("for_sam").id
    await db_session.commit()
    resp = await _send(client, w, "for_sam", "override", _override(subject="Changed"))
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    kept = await _issue(db_session, w)
    assert kept is not None and kept.subject == issue.subject
    assert await exceptions_of(db_session, w.pattern_id) == []


async def test_generation_drops_stored_fields_that_fail_the_checks(db_session: AsyncSession, world: World) -> None:
    """An override saved before its fields were checked cannot stop the series; its valid fields still apply."""
    w = world
    db_session.add(
        RecurrenceException(
            recurring_pattern_id=w.pattern_id,
            occurrence_at=DTSTART,
            kind="override",
            override_payload={"subject": 123, "estimated_hours": "soon", "status_id": 1, "description": "Kept"},
        )
    )
    await db_session.commit()
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await RecurringPatternService().materialize(db_session, pattern, DTSTART)
    await db_session.commit()
    issue = await _issue(db_session, w)
    assert issue is not None
    assert (issue.subject, issue.description, issue.estimated_hours) == ("Daily check", "Kept", None)
