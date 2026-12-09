"""The recurring pattern read rule over REST, the web pages and the agenda (world: ``pattern_visibility_world``).

A private pattern is seen like its private issues: by its owner and an
administrator, never by a member at ``default`` visibility who does not own it
nor by one at ``own`` visibility. An agent acting for a person sees only what
both may see. A hidden pattern answers every path, writes included, with the
404 of an unknown id, and lists, pages and the agenda leave it out.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from tests.integration.pattern_visibility_world import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Who sees which pattern (the module docstring of the world).
SEES: dict[str, set[str]] = {
    "owner": {"secret", "shared"},
    "admin": {"secret", "shared"},
    "member": {"shared"},
    "narrow": set(),
    "for_member": {"shared"},
    "for_narrow": set(),
    "for_owner": {"shared"},
}
UNKNOWN_ID = 2_000_000_000


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RPV")


def _hidden(w: World) -> list[tuple[str, str]]:
    return [(who, name) for who, seen in SEES.items() for name in ("secret", "shared") if name not in seen]


def _assert_not_found(resp: Response, pattern_id: int, unknown: Response) -> None:
    """*resp* is the 404 an unknown id gets, word for word but the id."""
    assert resp.status_code == 404, resp.text
    assert resp.json() == _with_id(unknown.json(), UNKNOWN_ID, pattern_id)


def _with_id(body: Any, old: int, new: int) -> Any:
    if isinstance(body, dict):
        return {k: _with_id(v, old, new) for k, v in body.items()}
    if isinstance(body, list):
        return [_with_id(v, old, new) for v in body]
    if isinstance(body, str):
        return body.replace(str(old), str(new))
    return body


@pytest.mark.parametrize("who", sorted(SEES))
async def test_list_shows_only_visible_patterns(client: AsyncClient, world: World, who: str) -> None:
    w = world
    resp = await client.get(f"{w.base}/", headers=w.auth(who))
    assert resp.status_code == 200, resp.text
    assert {p["id"] for p in resp.json()} == {w.pid(name) for name in SEES[who]}


@pytest.mark.parametrize("who", sorted(SEES))
async def test_get_and_preview_follow_the_rule(client: AsyncClient, world: World, who: str) -> None:
    w = world
    unknown = await client.get(f"{w.base}/{UNKNOWN_ID}/", headers=w.auth(who))
    unknown_preview = await client.get(f"{w.base}/{UNKNOWN_ID}/occurrences/", headers=w.auth(who))
    for name in ("secret", "shared"):
        resp = await client.get(f"{w.base}/{w.pid(name)}/", headers=w.auth(who))
        preview = await client.get(f"{w.base}/{w.pid(name)}/occurrences/", headers=w.auth(who))
        if name in SEES[who]:
            assert resp.status_code == 200 and resp.json()["id"] == w.pid(name), resp.text
            assert preview.status_code == 200, preview.text
        else:
            _assert_not_found(resp, w.pid(name), unknown)
            _assert_not_found(preview, w.pid(name), unknown_preview)


async def _writes(client: AsyncClient, w: World, who: str, pattern_id: int, lock: int) -> list[Response]:
    base, headers = f"{w.base}/{pattern_id}", w.auth(who)
    occurrence = {"occurrence_at": w.patterns["shared"].dtstart.isoformat()}
    split_body = {
        **occurrence,
        "new_pattern": {
            "name": "Split",
            "template_tracker_id": w.tracker.id,
            "template_subject": "Split",
            "freq": "daily",
            "dtstart": occurrence["occurrence_at"],
            "timezone": "UTC",
        },
    }
    return [
        await client.patch(f"{base}/", json={"name": "Renamed", "lock_version": lock}, headers=headers),
        await client.post(f"{base}/skip/", json=occurrence, headers=headers),
        await client.post(f"{base}/override/", json={**occurrence, "payload": {"subject": "X"}}, headers=headers),
        await client.post(f"{base}/split/", json=split_body, headers=headers),
        await client.post(f"{base}/take-over/", json={"lock_version": lock}, headers=headers),
        await client.delete(f"{base}/", headers=headers),
    ]


async def test_writes_to_a_hidden_pattern_answer_like_an_unknown_one(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    for who, name in _hidden(w):
        pattern = w.patterns[name]
        unknown = await _writes(client, w, who, UNKNOWN_ID, pattern.lock_version)
        hidden = await _writes(client, w, who, pattern.id, pattern.lock_version)
        for got, expected in zip(hidden, unknown, strict=True):
            assert expected.status_code == 404, (who, expected.text)
            _assert_not_found(got, pattern.id, expected)
    stored = (await db_session.execute(select(RecurringPattern.name).order_by(RecurringPattern.id))).scalars().all()
    assert stored == ["RPV secret pattern", "RPV shared pattern"]
    assert await db_session.scalar(select(func.count(RecurrenceException.id))) == 0


async def test_owner_still_writes_to_the_private_pattern(client: AsyncClient, world: World) -> None:
    w = world
    pattern = w.patterns["secret"]
    resp = await client.patch(
        f"{w.base}/{pattern.id}/",
        json={"name": "Renamed by owner", "lock_version": pattern.lock_version},
        headers=w.auth("owner"),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Renamed by owner"


@pytest.mark.parametrize("who", sorted(SEES))
async def test_agenda_lists_only_visible_patterns(client: AsyncClient, world: World, who: str) -> None:
    w = world
    resp = await client.get(
        "/api/v1/agenda/",
        params={"scope": f"project:{w.project.key}", "kinds": "recurring"},
        headers=w.auth(who),
    )
    assert resp.status_code == 200, resp.text
    urls = {item["url"] for item in resp.json()["items"]}
    expected = {f"/projects/{w.project.key}/recurring-patterns/{w.pid(name)}/" for name in SEES[who]}
    assert urls == expected


@pytest.mark.parametrize("who", ["owner", "admin", "member", "narrow"])
async def test_web_pages_follow_the_rule(client: AsyncClient, world: World, who: str) -> None:
    w = world
    client.cookies.update(w.cookie(who))
    base = f"/projects/{w.project.key}/recurring-patterns"
    listing = await client.get(f"{base}/")
    settings = await client.get(f"/projects/{w.project.key}/settings/")
    assert listing.status_code == 200 and settings.status_code == 200, (listing.text[:300], settings.text[:300])
    for name in ("secret", "shared"):
        detail = await client.get(f"{base}/{w.pid(name)}/")
        edit = await client.get(f"{base}/{w.pid(name)}/edit/")
        label = f"RPV {name} pattern"
        if name in SEES[who]:
            assert detail.status_code == 200 and edit.status_code == 200
            assert label in listing.text and label in settings.text
        else:
            assert detail.status_code == 404 and edit.status_code == 404
            assert label not in listing.text and label not in settings.text
            assert f"RPV {name} subject" not in listing.text and f"RPV {name} subject" not in settings.text
