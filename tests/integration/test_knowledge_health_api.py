"""``/api/v1/projects/{key}/knowledge-report/``: the report, its pages and counts, dismissals and who sees what.

Every request goes through a non-admin member's own API key. The service clock is pinned to ``NOW``.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import knowledge_health_report
from tests.integration.decision_world import call
from tests.integration.knowledge_health_world import (
    NOW,
    World,
    add_issue,
    add_page,
    at,
    build_world,
    change_issue,
    days_before,
    finish,
    link,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(knowledge_health_report, "utcnow", lambda: NOW)
    return await build_world(db_session, "KHA")


async def _get(client: AsyncClient, world: World, who: str, **params: object) -> dict:
    resp = await call(client, world, who, "GET", world.base, params=params)  # type: ignore[arg-type]
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _orphans(db: AsyncSession, world: World, count: int) -> list:
    return [await add_page(db, world, f"Lonely {n:02d}", edited=at(f"2026-11-{n:02d}")) for n in range(1, count + 1)]


async def test_pages_and_totals(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    await _orphans(db_session, world, 5)
    await db_session.commit()
    first = await _get(client, world, "viewer", rules="orphan_page", limit=2)
    assert first["rules"] == ["orphan_page"]
    assert first["total_count"] == 5 and first["totals"] == {"orphan_page": 5}
    assert [i["title"] for i in first["items"]] == ["Lonely 05", "Lonely 04"]
    rest = await _get(client, world, "viewer", rules="orphan_page", limit=2, offset=4)
    assert [i["title"] for i in rest["items"]] == ["Lonely 01"]
    everything = await _get(client, world, "viewer")
    assert everything["rules"] == [
        "stale_page",
        "resolved_without_docs",
        "decision_without_issue",
        "orphan_page",
        "broken_link",
        "action_item_without_issue",
    ]
    item = everything["items"][0]
    assert set(item) >= {"rule", "subject_ref", "title", "reason", "facts", "detected_at", "fingerprint", "dismissal"}

    unknown = await call(client, world, "viewer", "GET", world.base, params={"rules": "nope"})
    assert unknown.status_code == 422 and unknown.json()["errors"][0]["code"] == "unknown_rule"
    too_many = await call(client, world, "viewer", "GET", world.base, params={"rules": ["orphan_page"] * 21})
    assert too_many.status_code == 422


async def test_a_project_you_may_not_read_is_not_found(client: AsyncClient, world: World) -> None:
    hidden = f"/api/v1/projects/{world.hidden.key}/knowledge-report/"
    missing = "/api/v1/projects/NOSUCHKEY/knowledge-report/"
    for path in (hidden, missing):
        resp = await call(client, world, "viewer", "GET", path)
        assert resp.status_code == 404
    # A key limited to another project does not reach this one.
    resp = await call(client, world, "scoped", "GET", world.base)
    assert resp.status_code == 404


async def test_dismiss_needs_the_permission_of_the_finding(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    [page] = await _orphans(db_session, world, 1)
    feature = await add_issue(db_session, world, "Export", created=days_before(40))
    await finish(db_session, world, feature, when=days_before(10))
    await db_session.commit()
    dismissals = world.base + "dismissals/"
    body = {"rule": "orphan_page", "subject_ref": world.page_ref(page)}
    denied = await call(client, world, "viewer", "POST", dismissals, json=body)
    assert denied.status_code == 403
    issue_body = {"rule": "resolved_without_docs", "subject_ref": world.ref(feature), "reason": "Internal only"}
    assert (await call(client, world, "viewer", "POST", dismissals, json=issue_body)).status_code == 403

    made = await call(client, world, "editor", "POST", dismissals, json=body)
    assert made.status_code == 201, made.text
    assert made.json()["subject_ref"] == world.page_ref(page)
    made_issue = await call(client, world, "editor", "POST", dismissals, json=issue_body)
    assert made_issue.status_code == 201 and made_issue.json()["reason"] == "Internal only"

    report = await _get(client, world, "viewer", rules=["orphan_page", "resolved_without_docs"])
    assert report["items"] == []
    assert report["dismissed"] == {"orphan_page": 1, "resolved_without_docs": 1}
    listed = await _get(client, world, "viewer", rules="orphan_page", include_dismissed="true")
    [item] = listed["items"]
    assert item["dismissal"]["dismissed_by"] == "kha_editor" and item["dismissal"]["current"] is True

    # No such finding (the home page is never an orphan), a wrong rule, a ref of another project: 404 / 422.
    home = {"rule": "orphan_page", "subject_ref": f"wiki:{world.prefix}/home"}
    assert (await call(client, world, "editor", "POST", dismissals, json=home)).status_code == 404
    other = {"rule": "orphan_page", "subject_ref": f"wiki:{world.other.key}/lonely-01"}
    assert (await call(client, world, "editor", "POST", dismissals, json=other)).status_code == 404
    wrong = {"rule": "nope", "subject_ref": world.page_ref(page)}
    assert (await call(client, world, "editor", "POST", dismissals, json=wrong)).status_code == 422

    removed_by_viewer = await call(client, world, "viewer", "DELETE", f"{dismissals}{made.json()['id']}/")
    assert removed_by_viewer.status_code == 403
    removed = await call(client, world, "editor", "DELETE", f"{dismissals}{made.json()['id']}/")
    assert removed.status_code == 204
    back = await _get(client, world, "viewer", rules="orphan_page")
    assert [i["subject_ref"] for i in back["items"]] == [world.page_ref(page)]
    again = await call(client, world, "editor", "DELETE", f"{dismissals}{made.json()['id']}/")
    assert again.status_code == 404


async def test_a_private_issue_as_subject_and_as_evidence(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    secret = await add_issue(db_session, world, "Secret vendor terms", created=days_before(40), is_private=True)
    hidden_feature = await add_issue(db_session, world, "Secret rollout", created=days_before(40), is_private=True)
    page = await add_page(db_session, world, "Vendor notes", edited=days_before(30))
    await link(db_session, world, page, secret, "documents")
    for issue in (secret, hidden_feature):
        await finish(db_session, world, issue, when=days_before(10))
    await db_session.commit()

    manager = await _get(client, world, "manager", rules=["stale_page", "resolved_without_docs"])
    viewer = await _get(client, world, "viewer", rules=["stale_page", "resolved_without_docs"])
    assert manager["totals"] == {"stale_page": 1, "resolved_without_docs": 1}
    assert viewer["totals"] == {"stale_page": 0, "resolved_without_docs": 0}
    manager_text, viewer_text = str(manager), str(viewer)
    for key in (world.ref(secret), world.ref(hidden_feature)):
        assert key in manager_text
        assert key not in viewer_text
    assert "Secret" not in viewer_text

    # Dismissing what you may not see is the same 404 as a finding that does not exist.
    body = {"rule": "resolved_without_docs", "subject_ref": world.ref(hidden_feature)}
    viewer_scoped = await call(client, world, "viewer", "POST", world.base + "dismissals/", json=body)
    assert viewer_scoped.status_code == 404


async def test_a_dismissed_finding_returns_when_the_facts_change(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    issue = await add_issue(db_session, world, "Payment retries", created=at("2026-11-01"))
    page = await add_page(db_session, world, "Payment design", edited=at("2026-11-10"))
    await link(db_session, world, page, issue, "documents")
    await finish(db_session, world, issue, when=at("2026-11-20"))
    await db_session.commit()
    body = {"rule": "stale_page", "subject_ref": world.page_ref(page)}
    made = await call(client, world, "editor", "POST", world.base + "dismissals/", json=body)
    assert made.status_code == 201
    assert (await _get(client, world, "viewer", rules="stale_page"))["totals"] == {"stale_page": 0}

    # Reopened after the dismissal (the service clock stands at NOW): newer evidence undoes it.
    await change_issue(db_session, world, issue, when=NOW + timedelta(hours=1), status_id=world.statuses["new"].id)
    await db_session.commit()
    back = await _get(client, world, "viewer", rules="stale_page")
    [item] = back["items"]
    assert item["dismissal"]["current"] is False and item["fingerprint"] == made.json()["fingerprint"]
    assert back["totals"] == {"stale_page": 1} and back["dismissed"] == {"stale_page": 0}


async def test_project_settings_round_trip(client: AsyncClient, world: World) -> None:
    path = f"/api/v1/projects/{world.project.key}/"
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        path,
        json={"knowledge_health": {"stale_page": {"grace_days": 3}, "resolved_without_docs": {"trackers": [" Bug "]}}},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["knowledge_health"] == {
        "stale_page": {"grace_days": 3},
        "resolved_without_docs": {"trackers": ["Bug"], "closed_within_days": 90},
        "decision_without_issue": {"older_than_days": 14},
        "action_item_without_issue": {"older_than_days": 3},
    }
    bad = await call(
        client, world, "manager", "PATCH", path, json={"knowledge_health": {"stale_page": {"grace_days": -1}}}
    )
    assert bad.status_code == 422
    unknown = await call(client, world, "manager", "PATCH", path, json={"knowledge_health": {"nope": {}}})
    assert unknown.status_code == 422
