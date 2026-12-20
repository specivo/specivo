"""The scheduling REST surface: preview and apply, schedule conflicts on PATCH, and a relation's delay.

Every apply is proven by re-reading the stored issues (start **and** due),
every preview by proving nothing was written. Permission cases run with
non-admin members (an administrator passes every check): Alex edits, Priya
views, Nora is no member. Hidden issues are checked to be absent from the
whole response body, by key and by subject.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.models.workflow import WorkflowFieldRule
from specivo.schemas.issue import IssueCreate
from specivo.services import scheduling_service
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from specivo.services.workflow_service import WorkflowService
from tests.factories.lookups import TrackerFactory
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_EDITING = ["view_issues", "add_issues", "edit_issues", "manage_issue_relations"]
_SECRET = "Quiet harbour plan"


def dec(day: int) -> date:
    return date(2026, 12, day)


@dataclass
class Cast:
    world: World
    alex: User  # edits issues in both projects, in Asia/Bangkok
    priya: User  # views the home project only
    nora: User  # no member of anything


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    world = await build_world(db_session, "SAP")
    alex = UserFactory.build(login="sap_alex", status="active", timezone="Asia/Bangkok")
    priya = UserFactory.build(login="sap_priya", status="active")
    nora = UserFactory.build(login="sap_nora", status="active")
    db_session.add_all([alex, priya, nora])
    await db_session.commit()
    await grant(db_session, alex, world.home, _EDITING)
    await grant(db_session, alex, world.hidden, _EDITING)
    await grant(db_session, priya, world.home, ["view_issues"])
    return Cast(world, alex, priya, nora)


def auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


async def dated(
    db: AsyncSession, cast: Cast, subject: str, start: date | None, due: date | None, *, project=None, **kw
) -> Issue:
    project = project or cast.world.home
    created = await IssueService().create(
        db,
        project,
        IssueCreate(
            project_key=project.key,
            tracker_id=cast.world.tracker_id,
            subject=subject,
            start_date=start,
            due_date=due,
            **kw,
        ),
        cast.world.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


async def link(db: AsyncSession, pred: Issue, succ: Issue, delay: int | None = 0, kind: str = "precedes") -> int:
    relation = IssueRelation(issue_from_id=pred.id, issue_to_id=succ.id, relation_type=kind, delay=delay)
    db.add(relation)
    await db.commit()
    return relation.id


async def reread(db: AsyncSession, *issues: Issue) -> list[tuple[date | None, date | None]]:
    out = []
    for item in issues:
        await db.refresh(item)
        out.append((item.start_date, item.due_date))
    return out


async def journal_count(db: AsyncSession, *issues: Issue) -> int:
    ids = [i.id for i in issues]
    return int(await db.scalar(select(func.count(Journal.id)).where(Journal.issue_id.in_(ids))) or 0)


async def chain(db: AsyncSession, cast: Cast) -> tuple[Issue, Issue, Issue]:
    a = await dated(db, cast, "Lay the foundation", dec(1), dec(5))
    b = await dated(db, cast, "Raise the walls", dec(6), dec(10))
    c = await dated(db, cast, "Fit the roof", dec(11), dec(12))
    await link(db, a, b, 0)
    await link(db, b, c, 2)
    return a, b, c


def body(a: Issue, due: str = "2026-12-08", **extra) -> dict:
    return {"changes": [{"issue": a.display_key, "due_date": due}], **extra}


def error(resp) -> dict:
    (err,) = resp.json()["errors"]
    return err


# ---------------------------------------------------------------------------
# Preview and apply
# ---------------------------------------------------------------------------


class TestPreviewAndApply:
    async def test_preview_returns_the_plan_and_writes_nothing(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        before = await journal_count(db_session, a, b, c)
        resp = await client.post("/api/v1/scheduling/preview/", json=body(a), headers=auth(cast.alex))
        assert resp.status_code == 200, resp.text
        plan = resp.json()
        assert (plan["mode"], plan["applied"], plan["applicable"], plan["hidden_affected"]) == (
            "push",
            False,
            True,
            False,
        )
        assert plan["may_move"] == []
        assert [
            (m["issue"], m["subject"], m["old_start_date"], m["old_due_date"], m["start_date"], m["due_date"])
            for m in plan["moves"]
        ] == [
            (a.display_key, "Lay the foundation", "2026-12-01", "2026-12-05", "2026-12-01", "2026-12-08"),
            (b.display_key, "Raise the walls", "2026-12-06", "2026-12-10", "2026-12-09", "2026-12-13"),
            (c.display_key, "Fit the roof", "2026-12-11", "2026-12-12", "2026-12-16", "2026-12-17"),
        ]
        assert [(m["because"], m["because_issue"], m["delay"]) for m in plan["moves"][1:]] == [
            ("follows", a.display_key, 0),
            ("follows", b.display_key, 2),
        ]
        assert plan["plan_token"] and plan["blocked"] == [] and plan["conflicts_remaining"] == []
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]
        assert await journal_count(db_session, a, b, c) == before

    async def test_apply_with_the_token_writes_every_move(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        token = (await client.post("/api/v1/scheduling/preview/", json=body(a), headers=auth(cast.alex))).json()[
            "plan_token"
        ]
        resp = await client.post("/api/v1/scheduling/apply/", json=body(a, plan_token=token), headers=auth(cast.alex))
        assert resp.status_code == 200, resp.text
        assert resp.json()["applied"] is True
        assert [m["issue"] for m in resp.json()["moves"]] == [a.display_key, b.display_key, c.display_key]
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(9), dec(13)), (dec(16), dec(17))]

    async def test_applying_the_same_token_again_is_plan_changed_never_a_double_shift(
        self, client: AsyncClient, db_session, cast
    ):
        a, b, c = await chain(db_session, cast)
        preview = await client.post("/api/v1/scheduling/preview/", json=body(a), headers=auth(cast.alex))
        payload = body(a, plan_token=preview.json()["plan_token"])
        assert (
            await client.post("/api/v1/scheduling/apply/", json=payload, headers=auth(cast.alex))
        ).status_code == 200
        again = await client.post("/api/v1/scheduling/apply/", json=payload, headers=auth(cast.alex))
        assert again.status_code == 409
        assert error(again)["code"] == "plan_changed"
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(9), dec(13)), (dec(16), dec(17))]

    async def test_a_stale_token_after_a_concurrent_edit_is_refused(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        token = (await client.post("/api/v1/scheduling/preview/", json=body(a), headers=auth(cast.alex))).json()[
            "plan_token"
        ]
        # Someone else edits B in between.
        edit = await client.patch(
            f"/api/v1/issues/{b.display_key}/",
            json={"done_ratio": 30, "lock_version": b.lock_version},
            headers=auth(cast.alex),
        )
        assert edit.status_code == 200, edit.text
        resp = await client.post("/api/v1/scheduling/apply/", json=body(a, plan_token=token), headers=auth(cast.alex))
        assert resp.status_code == 409
        assert error(resp)["code"] == "plan_changed"
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]

    async def test_apply_without_a_token_is_422(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.post("/api/v1/scheduling/apply/", json=body(a), headers=auth(cast.alex))
        assert resp.status_code == 422
        assert error(resp)["field"] == "plan_token"

    async def test_several_changes_in_one_window(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        d = await dated(db_session, cast, "Order tiles", dec(2), dec(3))
        e = await dated(db_session, cast, "Lay tiles", dec(4), dec(6))
        await link(db_session, d, e, 1)
        payload = {
            "changes": [
                {"issue": a.display_key, "due_date": "2026-12-08"},
                {"issue": d.display_key, "start_date": "2026-12-03", "due_date": "2026-12-04"},
            ]
        }
        token = (await client.post("/api/v1/scheduling/preview/", json=payload, headers=auth(cast.alex))).json()[
            "plan_token"
        ]
        resp = await client.post(
            "/api/v1/scheduling/apply/", json={**payload, "plan_token": token}, headers=auth(cast.alex)
        )
        assert resp.status_code == 200, resp.text
        assert await reread(db_session, a, b, c, d, e) == [
            (dec(1), dec(8)),
            (dec(9), dec(13)),
            (dec(16), dec(17)),
            (dec(3), dec(4)),
            (dec(6), dec(8)),
        ]

    async def test_shift_moves_followers_earlier(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        payload = {"changes": [{"issue": a.display_key, "due_date": "2026-12-03"}], "mode": "shift"}
        token = (await client.post("/api/v1/scheduling/preview/", json=payload, headers=auth(cast.alex))).json()[
            "plan_token"
        ]
        resp = await client.post(
            "/api/v1/scheduling/apply/", json={**payload, "plan_token": token}, headers=auth(cast.alex)
        )
        assert resp.status_code == 200, resp.text
        assert await reread(db_session, a, b, c) == [(dec(1), dec(3)), (dec(4), dec(8)), (dec(9), dec(10))]

    async def test_a_bangkok_caller_s_date_is_stored_as_sent(self, client: AsyncClient, db_session, cast):
        """Dates are plain dates: no shift by the caller's time zone (Asia/Bangkok is UTC+7)."""
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        payload = body(a, due="2026-12-08")
        token = (await client.post("/api/v1/scheduling/preview/", json=payload, headers=auth(cast.alex))).json()[
            "plan_token"
        ]
        resp = await client.post(
            "/api/v1/scheduling/apply/", json={**payload, "plan_token": token}, headers=auth(cast.alex)
        )
        assert resp.status_code == 200
        assert resp.json()["moves"][0]["due_date"] == "2026-12-08"
        assert await reread(db_session, a) == [(dec(1), dec(8))]


# ---------------------------------------------------------------------------
# Validation and errors
# ---------------------------------------------------------------------------


class TestErrors:
    @pytest.mark.parametrize(
        ("change", "field"),
        [
            ({"start_date": "2026-13-40"}, "changes.0.start_date"),
            ({"due_date": "next week"}, "changes.0.due_date"),
            ({"start_date": "2026-12-09", "due_date": "2026-12-08"}, "changes.0.due_date"),
            # Only a start, after the issue's current due date (5 Dec).
            ({"start_date": "2026-12-07"}, "changes.0.start_date"),
            # Only a due date, before the issue's current start (1 Dec): the date sent is named.
            ({"due_date": "2026-11-30"}, "changes.0.due_date"),
        ],
    )
    async def test_bad_dates_are_422_with_the_field(self, client: AsyncClient, db_session, cast, change, field):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        payload = {"changes": [{"issue": a.display_key, **change}]}
        resp = await client.post("/api/v1/scheduling/preview/", json=payload, headers=auth(cast.alex))
        assert resp.status_code == 422, resp.text
        assert error(resp)["field"] == field
        assert await reread(db_session, a) == [(dec(1), dec(5))]

    async def test_an_empty_change_list_and_a_bad_mode_are_422(self, client: AsyncClient, cast):
        assert (
            await client.post("/api/v1/scheduling/preview/", json={"changes": []}, headers=auth(cast.alex))
        ).status_code == 422
        resp = await client.post(
            "/api/v1/scheduling/preview/",
            json={"changes": [{"issue": "SAPH-1"}], "mode": "sideways"},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 422
        assert error(resp)["field"] == "mode"

    async def test_dates_pushed_past_the_calendar_are_422_not_500(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        last = await dated(db_session, cast, "Close the books", date(9999, 12, 28), date(9999, 12, 30))
        await link(db_session, a, last)
        resp = await client.post("/api/v1/scheduling/preview/", json=body(a, mode="shift"), headers=auth(cast.alex))
        assert resp.status_code == 422, resp.text
        assert error(resp)["field"] == "changes"
        assert await reread(db_session, a, last) == [(dec(1), dec(5)), (date(9999, 12, 28), date(9999, 12, 30))]

    async def test_more_than_100_changes_is_422(self, client: AsyncClient, cast):
        payload = {"changes": [{"issue": f"SAPH-{n}", "due_date": "2026-12-08"} for n in range(1, 102)]}
        resp = await client.post("/api/v1/scheduling/preview/", json=payload, headers=auth(cast.alex))
        assert resp.status_code == 422
        assert error(resp)["field"].startswith("changes")

    async def test_the_mixed_cycle_is_scheduling_cycle(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Approve", dec(1), dec(2))
        parent = await dated(db_session, cast, "Build", dec(3), dec(6))
        child = await dated(db_session, cast, "Frame", dec(3), dec(6), parent_id=parent.id)
        await link(db_session, a, parent)
        await link(db_session, child, a)
        resp = await client.post("/api/v1/scheduling/preview/", json=body(a, due="2026-12-04"), headers=auth(cast.alex))
        assert resp.status_code == 422
        assert error(resp)["code"] == "scheduling_cycle"
        assert await reread(db_session, a, parent, child) == [(dec(1), dec(2)), (dec(3), dec(6)), (dec(3), dec(6))]

    async def test_a_cascade_over_the_cap_is_cascade_too_large(
        self, client: AsyncClient, db_session, cast, monkeypatch
    ):
        a, _b, _c = await chain(db_session, cast)
        monkeypatch.setattr(scheduling_service, "MAX_LOADED", 2)
        resp = await client.post("/api/v1/scheduling/preview/", json=body(a), headers=auth(cast.alex))
        assert resp.status_code == 422
        assert error(resp)["code"] == "cascade_too_large"


class TestLockVersion:
    """A change may name the lock_version its dates were based on (the timeline's dragged bar)."""

    async def test_the_current_lock_version_previews_and_applies(self, client: AsyncClient, db_session, cast):
        a, b, _c = await chain(db_session, cast)
        payload = {"changes": [{"issue": a.display_key, "due_date": "2026-12-08", "lock_version": a.lock_version}]}
        preview = await client.post("/api/v1/scheduling/preview/", json=payload, headers=auth(cast.alex))
        assert preview.status_code == 200, preview.text
        token = preview.json()["plan_token"]
        resp = await client.post(
            "/api/v1/scheduling/apply/", json={**payload, "plan_token": token}, headers=auth(cast.alex)
        )
        assert resp.status_code == 200, resp.text
        assert await reread(db_session, a, b) == [(dec(1), dec(8)), (dec(9), dec(13))]

    async def test_a_stale_lock_version_is_refused_on_preview(self, client: AsyncClient, db_session, cast):
        a, b, _ = await chain(db_session, cast)
        stale = {"changes": [{"issue": a.display_key, "due_date": "2026-12-08", "lock_version": a.lock_version - 1}]}
        resp = await client.post("/api/v1/scheduling/preview/", json=stale, headers=auth(cast.alex))
        assert resp.status_code == 409, resp.text
        err = error(resp)
        assert err["code"] == "conflict_lock_version"
        assert a.display_key in err["message"] and b.display_key not in resp.text

    async def test_one_stale_change_in_a_batch_refuses_all_of_it(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        batch = {
            "changes": [
                {"issue": a.display_key, "due_date": "2026-12-08", "lock_version": a.lock_version},
                {"issue": c.display_key, "due_date": "2026-12-20", "lock_version": c.lock_version + 1},
            ]
        }
        before = await journal_count(db_session, a, b, c)
        for url, body in (
            ("/api/v1/scheduling/preview/", batch),
            ("/api/v1/scheduling/apply/", {**batch, "plan_token": "a-token-from-an-earlier-preview"}),
        ):
            resp = await client.post(url, json=body, headers=auth(cast.alex))
            assert resp.status_code == 409, (url, resp.text)
            err = error(resp)
            assert err["code"] == "conflict_lock_version"
            assert c.display_key in err["message"] and a.display_key not in err["message"]
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]
        assert await journal_count(db_session, a, b, c) == before

    async def test_an_issue_changed_between_preview_and_apply_is_refused_and_nothing_moves(
        self, client: AsyncClient, db_session, cast
    ):
        a, b, c = await chain(db_session, cast)
        payload = {"changes": [{"issue": a.display_key, "due_date": "2026-12-08", "lock_version": a.lock_version}]}
        token = (await client.post("/api/v1/scheduling/preview/", json=payload, headers=auth(cast.alex))).json()[
            "plan_token"
        ]
        # Someone else changes the issue meanwhile (its subject only: the dates stay).
        current = (await client.get(f"/api/v1/issues/{a.display_key}/", headers=auth(cast.alex))).json()
        edit = {"subject": "Lay the foundation slab", "lock_version": current["lock_version"]}
        assert (
            await client.patch(f"/api/v1/issues/{a.display_key}/", json=edit, headers=auth(cast.alex))
        ).status_code == 200
        before = await journal_count(db_session, a, b, c)
        resp = await client.post(
            "/api/v1/scheduling/apply/", json={**payload, "plan_token": token}, headers=auth(cast.alex)
        )
        assert resp.status_code == 409, resp.text
        assert error(resp)["code"] == "conflict_lock_version"
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]
        assert await journal_count(db_session, a, b, c) == before

    async def test_a_negative_lock_version_is_a_422(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        bad = {"changes": [{"issue": a.display_key, "due_date": "2026-12-08", "lock_version": -1}]}
        resp = await client.post("/api/v1/scheduling/preview/", json=bad, headers=auth(cast.alex))
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Who may: editor, viewer, non-member, hidden issues, a project-limited key
# ---------------------------------------------------------------------------


class TestPermissions:
    async def test_a_viewer_gets_403_and_a_non_member_404(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        viewer = await client.post("/api/v1/scheduling/preview/", json=body(a), headers=auth(cast.priya))
        assert viewer.status_code == 403
        assert error(viewer)["code"] == "permission_denied"
        outsider = await client.post("/api/v1/scheduling/preview/", json=body(a), headers=auth(cast.nora))
        assert outsider.status_code == 404
        assert error(outsider)["code"] == "not_found"
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]

    async def test_a_read_only_due_date_blocks_a_cascade(self, client: AsyncClient, db_session, cast):
        lead, follower, last = await chain(db_session, cast)
        tracker = TrackerFactory.build(default_status_id=follower.status_id)
        db_session.add(tracker)
        await db_session.flush()
        follower.tracker_id = tracker.id
        [role] = await WorkflowService().role_ids(db_session, cast.alex, follower.project_id)
        db_session.add(
            WorkflowFieldRule(
                tracker_id=tracker.id,
                role_id=role,
                status_id=follower.status_id,
                field_name="due_date",
                rule="readonly",
            )
        )
        await db_session.commit()
        preview = await client.post("/api/v1/scheduling/preview/", json=body(lead), headers=auth(cast.alex))
        assert preview.status_code == 200, preview.text
        plan = preview.json()
        assert [(item["issue"], item["reason"]) for item in plan["blocked"]] == [
            (follower.display_key, "workflow_rule")
        ]
        applied = await client.post(
            "/api/v1/scheduling/apply/", json=body(lead, plan_token=plan["plan_token"]), headers=auth(cast.alex)
        )
        assert applied.status_code == 403, applied.text
        assert error(applied)["code"] == "cascade_blocked"
        assert await reread(db_session, lead, follower, last) == [
            (dec(1), dec(5)),
            (dec(6), dec(10)),
            (dec(11), dec(12)),
        ]

    async def test_a_private_successor_is_only_flagged_and_blocks_apply(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, _SECRET, dec(6), dec(9), is_private=True)
        await link(db_session, a, secret)
        preview = await client.post(
            "/api/v1/scheduling/preview/", json=body(a, due="2026-12-07"), headers=auth(cast.alex)
        )
        assert preview.status_code == 200
        plan = preview.json()
        # The preview only says hidden issues follow; whether one moves shows on apply.
        assert (plan["hidden_affected"], plan["blocked"], plan["applicable"]) == (True, [], True)
        assert [m["issue"] for m in plan["moves"]] == [a.display_key]
        assert secret.display_key not in preview.text and _SECRET not in preview.text
        apply = await client.post(
            "/api/v1/scheduling/apply/",
            json=body(a, due="2026-12-07", plan_token=plan["plan_token"]),
            headers=auth(cast.alex),
        )
        assert apply.status_code == 403
        assert error(apply)["code"] == "cascade_blocked"
        assert error(apply)["details"] == {"blocked": [], "hidden_blocked": True}
        assert secret.display_key not in apply.text and _SECRET not in apply.text
        assert await reread(db_session, a, secret) == [(dec(1), dec(5)), (dec(6), dec(9))]

    async def test_the_preview_reads_the_same_whatever_the_hidden_follower_s_dates(
        self, client: AsyncClient, db_session, cast
    ):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, _SECRET, dec(20), dec(22), is_private=True)
        await link(db_session, a, secret)
        request = body(a, due="2026-12-10")
        first = await client.post("/api/v1/scheduling/preview/", json=request, headers=auth(cast.alex))
        secret.start_date, secret.due_date = dec(6), dec(8)  # now it would have to move
        await db_session.commit()
        second = await client.post("/api/v1/scheduling/preview/", json=request, headers=auth(cast.alex))
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        apply = await client.post(
            "/api/v1/scheduling/apply/",
            json={**request, "plan_token": second.json()["plan_token"]},
            headers=auth(cast.alex),
        )
        assert (apply.status_code, error(apply)["details"]) == (403, {"blocked": [], "hidden_blocked": True})

    async def test_a_follower_behind_a_hidden_issue_may_move_without_dates(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, _SECRET, dec(6), dec(9), is_private=True)
        after = await dated(db_session, cast, "Review", dec(10), dec(11))
        await link(db_session, a, secret)
        await link(db_session, secret, after, 3)
        resp = await client.post("/api/v1/scheduling/preview/", json=body(a, due="2026-12-07"), headers=auth(cast.alex))
        assert resp.status_code == 200
        plan = resp.json()
        assert [m["issue"] for m in plan["moves"]] == [a.display_key]
        assert [(m["issue"], m["subject"]) for m in plan["may_move"]] == [(after.display_key, "Review")]
        assert plan["hidden_affected"] is True
        assert "2026-12-1" not in resp.text.replace(plan["plan_token"], "")  # no date of the follower
        assert secret.display_key not in resp.text and _SECRET not in resp.text

    async def test_a_visible_successor_the_caller_may_not_edit_is_listed(self, client: AsyncClient, db_session, cast):
        """The editor may edit home but only view the other project, where the successor is."""
        lead = await dated(db_session, cast, "Design", dec(1), dec(5))
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        await link(db_session, lead, other)
        editor = UserFactory.build(login="sap_editor", status="active")
        db_session.add(editor)
        await db_session.commit()
        await grant(db_session, editor, cast.world.home, _EDITING)
        await grant(db_session, editor, cast.world.hidden, ["view_issues"])
        resp = await client.post("/api/v1/scheduling/preview/", json=body(lead, due="2026-12-07"), headers=auth(editor))
        assert resp.status_code == 200
        assert [(b["issue"], b["subject"], b["reason"]) for b in resp.json()["blocked"]] == [
            (other.display_key, "Manufacture", "not_permitted")
        ]
        assert resp.json()["applicable"] is False

    async def test_a_project_limited_key_flags_the_issue_outside_its_project(
        self, client: AsyncClient, db_session, cast
    ):
        lead = await dated(db_session, cast, "Design", dec(1), dec(5))
        outside = await dated(db_session, cast, "Ship the parts", dec(6), dec(9), project=cast.world.hidden)
        await link(db_session, lead, outside)
        _key, raw = await ApiKeyService().create_key(
            db_session, cast.alex.id, name="sap-home-only", scopes={"projects": [cast.world.home.key]}
        )
        await db_session.commit()
        limited = await client.post(
            "/api/v1/scheduling/preview/",
            json=body(lead, due="2026-12-07"),
            headers={"Authorization": f"Bearer {raw}"},
        )
        assert limited.status_code == 200, limited.text
        assert limited.json()["hidden_affected"] is True
        assert outside.display_key not in limited.text and "Ship the parts" not in limited.text
        # The same person without the key's limit sees and moves it.
        full = await client.post(
            "/api/v1/scheduling/preview/", json=body(lead, due="2026-12-07"), headers=auth(cast.alex)
        )
        assert [m["issue"] for m in full.json()["moves"]] == [lead.display_key, outside.display_key]


# ---------------------------------------------------------------------------
# PATCH an issue: one issue changes, conflicts are reported
# ---------------------------------------------------------------------------


class TestIssuePatch:
    async def test_patch_changes_only_the_issue_and_returns_its_conflicts(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        resp = await client.patch(
            f"/api/v1/issues/{a.display_key}/",
            json={"due_date": "2026-12-08", "lock_version": a.lock_version},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["due_date"] == "2026-12-08"
        assert resp.json()["schedule_conflicts"] == [
            {
                "predecessor": a.display_key,
                "successor": b.display_key,
                "delay": 0,
                "earliest_start": "2026-12-09",
                "start_date": "2026-12-06",
            }
        ]
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(6), dec(10)), (dec(11), dec(12))]

    async def test_no_conflicts_is_an_empty_list_and_null_clears_a_date(self, client: AsyncClient, db_session, cast):
        a, b, _c = await chain(db_session, cast)
        resp = await client.patch(
            f"/api/v1/issues/{a.display_key}/",
            json={"due_date": None, "lock_version": a.lock_version},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 200, resp.text
        assert (resp.json()["due_date"], resp.json()["schedule_conflicts"]) == (None, [])
        assert await reread(db_session, a, b) == [(dec(1), None), (dec(6), dec(10))]

    async def test_a_start_after_the_due_date_is_422_and_changes_nothing(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        resp = await client.patch(
            f"/api/v1/issues/{a.display_key}/",
            json={"start_date": "2026-12-07", "lock_version": a.lock_version},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 422, resp.text
        assert error(resp)["field"] == "due_date"
        assert await reread(db_session, a) == [(dec(1), dec(5))]

    async def test_creating_an_issue_starting_after_its_due_date_is_422(self, client: AsyncClient, db_session, cast):
        resp = await client.post(
            f"/api/v1/projects/{cast.world.home.key}/issues/",
            json={
                "project_key": cast.world.home.key,
                "tracker_id": cast.world.tracker_id,
                "subject": "Backwards",
                "start_date": "2026-12-09",
                "due_date": "2026-12-08",
            },
            headers=auth(cast.alex),
        )
        assert resp.status_code == 422, resp.text
        assert error(resp)["field"] == "due_date"

    async def test_an_edit_without_dates_reports_no_conflicts(self, client: AsyncClient, db_session, cast):
        a, b, _c = await chain(db_session, cast)
        await db_session.execute(Issue.__table__.update().where(Issue.id == a.id).values(due_date=dec(8)))
        await db_session.commit()
        await db_session.refresh(a)
        resp = await client.patch(
            f"/api/v1/issues/{a.display_key}/",
            json={"subject": "Lay the deep foundation", "lock_version": a.lock_version},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["schedule_conflicts"] == []

    async def test_a_delay_past_the_calendar_never_fails_the_edit(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        b = await dated(db_session, cast, "Report", dec(6), dec(9))
        await link(db_session, a, b, 3_000_000)
        resp = await client.patch(
            f"/api/v1/issues/{b.display_key}/",
            json={"due_date": "2026-12-10", "lock_version": b.lock_version},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["schedule_conflicts"] == []
        assert await reread(db_session, b) == [(dec(6), dec(10))]

    async def test_an_omitted_date_stays(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        resp = await client.patch(
            f"/api/v1/issues/{a.display_key}/",
            json={"done_ratio": 20, "lock_version": a.lock_version},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 200
        assert await reread(db_session, a) == [(dec(1), dec(5))]

    async def test_a_bangkok_caller_s_patched_date_is_stored_as_sent(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        resp = await client.patch(
            f"/api/v1/issues/{a.display_key}/",
            json={"due_date": "2026-12-08", "lock_version": a.lock_version},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 200
        assert await reread(db_session, a) == [(dec(1), dec(8))]


# ---------------------------------------------------------------------------
# PATCH a relation's delay
# ---------------------------------------------------------------------------


async def delay_details(db: AsyncSession, item: Issue) -> list[tuple[int, str, str | None, str | None]]:
    rows = await db.execute(
        select(Journal.user_id, JournalDetail.prop_key, JournalDetail.old_value, JournalDetail.new_value)
        .join(Journal, Journal.id == JournalDetail.journal_id)
        .where(Journal.issue_id == item.id, JournalDetail.property == "relation_delay")
    )
    return [tuple(r) for r in rows.all()]


class TestRelationDelay:
    async def test_changing_the_delay_records_both_sides_and_reports_the_conflict(
        self, client: AsyncClient, db_session, cast
    ):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        b = await dated(db_session, cast, "Cure", dec(6), dec(9))
        relation_id = await link(db_session, a, b, 0)
        resp = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 3}, headers=auth(cast.alex))
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert (out["issue_from_key"], out["issue_to_key"], out["relation_type"], out["delay"]) == (
            a.display_key,
            b.display_key,
            "precedes",
            3,
        )
        assert out["schedule_conflicts"] == [
            {
                "predecessor": a.display_key,
                "successor": b.display_key,
                "delay": 3,
                "earliest_start": "2026-12-09",
                "start_date": "2026-12-06",
            }
        ]
        assert await delay_details(db_session, a) == [(cast.alex.id, b.display_key, "0", "3")]
        assert await delay_details(db_session, b) == [(cast.alex.id, a.display_key, "0", "3")]
        # Nothing moved.
        assert await reread(db_session, a, b) == [(dec(1), dec(5)), (dec(6), dec(9))]

    async def test_clearing_the_delay_and_an_unchanged_delay(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        b = await dated(db_session, cast, "Cure", dec(9), dec(9))
        relation_id = await link(db_session, a, b, 2)
        same = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 2}, headers=auth(cast.alex))
        assert same.status_code == 200
        assert await delay_details(db_session, a) == []
        cleared = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": None}, headers=auth(cast.alex))
        assert (cleared.status_code, cleared.json()["delay"], cleared.json()["schedule_conflicts"]) == (200, None, [])
        assert await delay_details(db_session, a) == [(cast.alex.id, b.display_key, "2", None)]

    async def test_zero_and_no_delay_are_the_same(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        b = await dated(db_session, cast, "Cure", dec(9), dec(9))
        relation_id = await link(db_session, a, b, None)
        resp = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 0}, headers=auth(cast.alex))
        assert (resp.status_code, resp.json()["delay"]) == (200, None)
        assert resp.json()["issue_from_key"] == a.display_key and resp.json()["issue_to_key"] == b.display_key
        assert await delay_details(db_session, a) == []

    async def test_a_missing_relation_is_404(self, client: AsyncClient, cast):
        resp = await client.patch("/api/v1/relations/987654321/", json={"delay": 1}, headers=auth(cast.alex))
        assert resp.status_code == 404

    async def test_creating_a_relation_with_an_out_of_range_delay_is_422(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        b = await dated(db_session, cast, "Cure", dec(6), dec(9))
        resp = await client.post(
            f"/api/v1/issues/{a.display_key}/relations/",
            json={"issue_to_key": b.display_key, "relation_type": "precedes", "delay": 2_900_000},
            headers=auth(cast.alex),
        )
        assert resp.status_code == 422
        assert error(resp)["field"] == "delay"
        assert (
            await db_session.scalar(select(func.count(IssueRelation.id)).where(IssueRelation.issue_from_id == a.id))
            == 0
        )

    async def test_only_precedes_has_a_delay(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        b = await dated(db_session, cast, "Cure", dec(6), dec(9))
        relation_id = await link(db_session, a, b, None, kind="blocks")
        resp = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 1}, headers=auth(cast.alex))
        assert resp.status_code == 422
        assert error(resp)["field"] == "delay"

    async def test_out_of_range_delay_is_422(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        b = await dated(db_session, cast, "Cure", dec(6), dec(9))
        relation_id = await link(db_session, a, b)
        resp = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 99999}, headers=auth(cast.alex))
        assert resp.status_code == 422
        assert error(resp)["field"] == "delay"

    async def test_a_viewer_gets_403_a_non_member_404(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        b = await dated(db_session, cast, "Cure", dec(6), dec(9))
        relation_id = await link(db_session, a, b)
        viewer = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 1}, headers=auth(cast.priya))
        assert viewer.status_code == 403
        outsider = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 1}, headers=auth(cast.nora))
        assert outsider.status_code == 404
        assert await delay_details(db_session, a) == []

    async def test_the_change_is_hidden_from_a_reader_who_may_not_see_the_other_issue(
        self, client: AsyncClient, db_session, cast
    ):
        a = await dated(db_session, cast, "Pour", dec(1), dec(5))
        other = await dated(db_session, cast, "Deliver steel", dec(6), dec(9), project=cast.world.hidden)
        relation_id = await link(db_session, a, other)
        resp = await client.patch(f"/api/v1/relations/{relation_id}/", json={"delay": 4}, headers=auth(cast.alex))
        assert resp.status_code == 200
        url = f"/api/v1/issues/{a.display_key}/?include=journals"
        alex_view = await client.get(url, headers=auth(cast.alex))
        priya_view = await client.get(url, headers=auth(cast.priya))
        assert "relation_delay" in alex_view.text and other.display_key in alex_view.text
        assert priya_view.status_code == 200
        assert "relation_delay" not in priya_view.text and other.display_key not in priya_view.text
