"""The privacy flag of issues and recurring patterns set by an agent acting for a person.

World: ``on_behalf_fields_world``.

A privacy other than the tracker's default, on a new issue or a saved
recurring pattern, and a change of an issue's flag need ``set_issues_private``
for the person as well as for the agent. ``for_dana`` (its account holds the
permission, its person does not) is refused with 403
``on_behalf_of_not_permitted``, an audit row, and nothing stored, over REST
and in a bulk edit. ``for_alex`` (its person holds it) and ``loner``
(autonomous) work as before; so do people, whose own permission decides.
Recurring generation asks the person again before each run of an agent's
pattern whose privacy differs from its tracker's default.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.integration.on_behalf_fields_world import (
    REFUSED,
    World,
    assert_privacy_refusal_audited,
    build_world,
    issues_titled,
    new_issue,
    new_pattern,
    pattern_body,
    pattern_count,
    refusals,
    stored_issue,
    stored_pattern,
)
from tests.integration.on_behalf_recurring_world import DTSTART, exceptions_of, issues_of

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ALLOWED = ("for_alex", "loner")
#: Two days and an hour after the first occurrence: three are due, the fourth is inside the one-day lead time.
NOW = DTSTART + timedelta(days=2, hours=1)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PRV")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    return await client.request(method, f"/api/v1{url}", json=body, headers={"Authorization": f"Bearer {token}"})


def _refused(resp: Response) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED, resp.text


def _issues(w: World) -> str:
    return f"/projects/{w.home.key}/issues/"


def _patterns(w: World) -> str:
    return f"/projects/{w.home.key}/recurring-patterns/"


# ---------------------------------------------------------------------------
# Issue create
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tracker", "is_private"), [("task", True), ("secret", False)], ids=["private-on-public", "public-on-private"]
)
async def test_create_refuses_a_privacy_other_than_the_default_for_a_person_without_the_permission(
    client: AsyncClient, db_session: AsyncSession, world: World, tracker: str, is_private: bool
) -> None:
    w = world
    body = {**_body(w, "Hidden", tracker), "is_private": is_private}
    _refused(await _send(client, w, "for_dana", "POST", _issues(w), body))
    assert await issues_titled(db_session, w, "Hidden") == []
    await assert_privacy_refusal_audited(db_session, w, "for_dana")


@pytest.mark.parametrize("tracker", ["task", "secret"])
async def test_create_with_the_tracker_default_needs_no_permission(
    client: AsyncClient, db_session: AsyncSession, world: World, tracker: str
) -> None:
    w = world
    default = tracker == "secret"
    for i, body in enumerate(
        [_body(w, f"Plain {tracker}", tracker), {**_body(w, f"Plain {tracker}", tracker), "is_private": default}]
    ):
        resp = await _send(client, w, "for_dana", "POST", _issues(w), body)
        assert resp.status_code == 201, (i, resp.text)
    assert {i.is_private for i in await issues_titled(db_session, w, f"Plain {tracker}")} == {default}
    assert await refusals(db_session, w.user("for_dana")) == []


@pytest.mark.parametrize("who", ALLOWED)
async def test_create_allows_a_private_issue_for_a_person_with_the_permission_and_an_autonomous_agent(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _send(client, w, who, "POST", _issues(w), {**_body(w, "Hidden", "task"), "is_private": True})
    assert resp.status_code == 201, resp.text
    (issue,) = await issues_titled(db_session, w, "Hidden")
    assert issue.is_private


@pytest.mark.parametrize(("who", "status"), [("alex", 201), ("dana", 403)])
async def test_people_keep_their_own_rule(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, status: int
) -> None:
    w = world
    resp = await _send(client, w, who, "POST", _issues(w), {**_body(w, "Hidden", "task"), "is_private": True})
    assert resp.status_code == status, resp.text
    if status == 403:
        assert resp.json()["errors"][0]["code"] != REFUSED
    assert len(await issues_titled(db_session, w, "Hidden")) == (status == 201)


def _body(w: World, subject: str, tracker: str) -> dict[str, Any]:
    return {"project_key": w.home.key, "tracker_id": w.trackers[tracker].id, "subject": subject}


# ---------------------------------------------------------------------------
# Issue update, single and bulk
# ---------------------------------------------------------------------------


async def test_update_refuses_a_privacy_change_for_a_person_without_the_permission(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await new_issue(db_session, w)
    body = {"is_private": True, "subject": "Renamed", "lock_version": issue.lock_version}
    _refused(await _send(client, w, "for_dana", "PATCH", f"/issues/{issue.display_key}/", body))
    row = await stored_issue(db_session, issue.id)
    assert not row.is_private and row.subject == "Existing"
    await assert_privacy_refusal_audited(db_session, w, "for_dana")


async def test_update_that_sends_the_current_privacy_back_is_no_change(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await new_issue(db_session, w)
    body = {"is_private": False, "subject": "Renamed", "lock_version": issue.lock_version}
    resp = await _send(client, w, "for_dana", "PATCH", f"/issues/{issue.display_key}/", body)
    assert resp.status_code == 200, resp.text
    assert (await stored_issue(db_session, issue.id)).subject == "Renamed"


@pytest.mark.parametrize("who", ALLOWED)
async def test_update_allows_a_privacy_change_for_a_person_with_the_permission_and_an_autonomous_agent(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    issue = await new_issue(db_session, w)
    body = {"is_private": True, "lock_version": issue.lock_version}
    resp = await _send(client, w, who, "PATCH", f"/issues/{issue.display_key}/", body)
    assert resp.status_code == 200, resp.text
    assert (await stored_issue(db_session, issue.id)).is_private


@pytest.mark.parametrize(
    ("who", "code"),
    [("for_dana", REFUSED), ("dana", "permission_denied"), ("for_alex", None), ("loner", None), ("alex", None)],
)
async def test_bulk_edit_checks_a_privacy_change_for_the_caller_and_its_person(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, code: str | None
) -> None:
    w = world
    issue = await new_issue(db_session, w)
    body = {"issue_ids": [issue.id], "updates": {"is_private": True}}
    resp = await _send(client, w, who, "POST", "/issues/bulk-update/", body)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    if code is None:
        assert [i["id"] for i in result["succeeded"]] == [issue.id]
        assert (await stored_issue(db_session, issue.id)).is_private
    else:
        assert [i["error"]["code"] for i in result["failed"]] == [code]
        assert not (await stored_issue(db_session, issue.id)).is_private
    if code == REFUSED:
        await assert_privacy_refusal_audited(db_session, w, who)


async def test_a_person_without_the_permission_still_may_not_change_privacy_over_rest(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The actor's own check moved from the route into ``IssueService.update``: the answer is unchanged."""
    w = world
    issue = await new_issue(db_session, w)
    body = {"is_private": True, "lock_version": issue.lock_version}
    resp = await _send(client, w, "dana", "PATCH", f"/issues/{issue.display_key}/", body)
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "permission_denied"
    assert not (await stored_issue(db_session, issue.id)).is_private


# ---------------------------------------------------------------------------
# Recurring pattern create and update
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tracker", "is_private"), [("task", True), ("secret", False)], ids=["private-on-public", "public-on-private"]
)
async def test_pattern_create_refuses_a_privacy_other_than_the_default(
    client: AsyncClient, db_session: AsyncSession, world: World, tracker: str, is_private: bool
) -> None:
    w = world
    body = pattern_body(w, "Hidden series", template_tracker_id=w.trackers[tracker].id, is_private=is_private)
    _refused(await _send(client, w, "for_dana", "POST", _patterns(w), body))
    assert await pattern_count(db_session, w) == 0
    await assert_privacy_refusal_audited(db_session, w, "for_dana")


async def test_pattern_create_with_the_default_privacy_needs_no_permission(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    body = pattern_body(w, "Secret series", template_tracker_id=w.secret.id)
    resp = await _send(client, w, "for_dana", "POST", _patterns(w), body)
    assert resp.status_code == 201, resp.text
    assert (await stored_pattern(db_session, resp.json()["id"])).is_private


@pytest.mark.parametrize("who", ALLOWED)
async def test_pattern_create_allows_a_private_series_for_a_person_with_the_permission(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _send(client, w, who, "POST", _patterns(w), pattern_body(w, "Hidden series", is_private=True))
    assert resp.status_code == 201, resp.text
    assert (await stored_pattern(db_session, resp.json()["id"])).is_private


@pytest.mark.parametrize(
    "changes",
    [{"is_private": True}, {"template_tracker_id": "secret", "is_private": False}],
    ids=["make-private", "public-on-private-tracker"],
)
async def test_pattern_update_refuses_a_privacy_other_than_the_default(
    client: AsyncClient, db_session: AsyncSession, world: World, changes: dict[str, Any]
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Daily check")
    body = {**changes, "name": "Renamed", "lock_version": pattern.lock_version}
    if "template_tracker_id" in body:
        body["template_tracker_id"] = w.secret.id
    _refused(await _send(client, w, "for_dana", "PATCH", f"{_patterns(w)}{pattern.id}/", body))
    row = await stored_pattern(db_session, pattern.id)
    assert (row.name, row.is_private, row.template_tracker_id) == ("Daily check", False, w.task.id)
    await assert_privacy_refusal_audited(db_session, w, "for_dana")


@pytest.mark.parametrize("who", ALLOWED)
async def test_pattern_update_allows_a_private_series_for_a_person_with_the_permission(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Daily check")
    body = {"is_private": True, "lock_version": pattern.lock_version}
    resp = await _send(client, w, who, "PATCH", f"{_patterns(w)}{pattern.id}/", body)
    assert resp.status_code == 200, resp.text
    assert (await stored_pattern(db_session, pattern.id)).is_private


@pytest.mark.parametrize(("who", "status"), [("for_dana", 403), ("for_alex", 201)])
async def test_a_split_into_a_private_series_is_judged_for_the_person(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, status: int
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Daily check")
    body = {
        "occurrence_at": (DTSTART + timedelta(days=2)).isoformat(),
        "new_pattern": pattern_body(w, "Hidden future", is_private=True),
    }
    resp = await _send(client, w, who, "POST", f"{_patterns(w)}{pattern.id}/split/", body)
    if status == 403:
        _refused(resp)
        assert await pattern_count(db_session, w) == 1
        assert (await stored_pattern(db_session, pattern.id)).until is None
        await assert_privacy_refusal_audited(db_session, w, who)
    else:
        assert resp.status_code == status, resp.text
        assert (await stored_pattern(db_session, resp.json()["id"])).is_private


async def test_pattern_update_of_other_fields_does_not_judge_the_stored_privacy(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent's own private series (saved for its person), so both of them see it."""
    w = world
    pattern = await new_pattern(db_session, w, "for_dana", "Hidden series", is_private=True)
    body = {"name": "Renamed", "lock_version": pattern.lock_version}
    resp = await _send(client, w, "for_dana", "PATCH", f"{_patterns(w)}{pattern.id}/", body)
    assert resp.status_code == 200, resp.text
    row = await stored_pattern(db_session, pattern.id)
    assert row.name == "Renamed" and row.is_private


# ---------------------------------------------------------------------------
# Recurring generation asks the person again
# ---------------------------------------------------------------------------


async def _materialize(db: AsyncSession, pattern_id: int) -> int:
    created = await RecurringPatternService().materialize(db, await stored_pattern(db, pattern_id), NOW)
    await db.commit()
    return len(created)


async def test_generation_skips_a_private_series_whose_person_may_not_set_privacy(
    db_session: AsyncSession, world: World
) -> None:
    """Saved without a principal (so unguarded), as if the person had the permission then and lost it since."""
    w = world
    pattern = await new_pattern(db_session, w, "for_dana", "Hidden series", is_private=True)

    assert await _materialize(db_session, pattern.id) == 0

    assert await issues_of(db_session, pattern.id) == []
    skips = await exceptions_of(db_session, pattern.id)
    assert [(e.kind, e.reason, e.missing_permission) for e in skips] == [("skip", REFUSED, "set_issues_private")] * 3
    assert (await stored_pattern(db_session, pattern.id)).enabled
    await assert_privacy_refusal_audited(db_session, w, "for_dana")


@pytest.mark.parametrize(("author", "is_private"), [("for_alex", True), ("loner", True), ("for_dana", False)])
async def test_generation_runs_when_the_person_may_set_privacy_or_the_series_keeps_the_default(
    db_session: AsyncSession, world: World, author: str, is_private: bool
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, author, "Series", is_private=is_private)

    assert await _materialize(db_session, pattern.id) == 4

    assert {i.is_private for i in await issues_of(db_session, pattern.id)} == {is_private}
    assert await refusals(db_session, w.user(author)) == []


async def test_generation_of_a_private_by_default_series_needs_no_permission(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_dana", "Secret series", template_tracker_id=w.secret.id)

    assert await _materialize(db_session, pattern.id) == 4
    assert {i.is_private for i in await issues_of(db_session, pattern.id)} == {True}
