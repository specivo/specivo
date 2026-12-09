"""What a scheduling preview shows of issues the caller may not see: nothing that depends on their dates or status.

Each case previews, changes only a hidden issue (its dates, or closes it),
previews again and expects the very same plan, token included. ``apply``
still judges the real graph: it refuses when a hidden issue would move, and
an apply after a hidden edit is ``plan_changed`` although the token is the
same.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.issue import Issue
from specivo.services.scheduling_planner import Change, Mode
from specivo.services.scheduling_service import CascadeBlockedError, PlanChangedError, SchedulingService
from tests.factories.lookups import StatusFactory
from tests.integration.link_graph_helpers import grant
from tests.services.test_scheduling_service import Cast, build_cast, dated, dec, precedes, reread

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_scheduling = SchedulingService()


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "SHD")


async def set_dates(db: AsyncSession, issue: Issue, start: date, due: date) -> None:
    """An edit of a hidden issue by someone else (the admin), outside any cascade."""
    issue.start_date, issue.due_date = start, due
    await db.commit()
    await db.refresh(issue)


class TestPushMode:
    async def test_a_hidden_follower_before_or_after_the_new_due_date_gives_the_same_preview(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(20), dec(22), private=True)
        after = await dated(db_session, cast, "Review", dec(23), dec(24))
        await precedes(db_session, a, secret)
        await precedes(db_session, secret, after)
        changes = [Change(a.id, due=dec(10))]

        far = await _scheduling.plan(db_session, cast.alex, changes)  # the secret starts after the 10th
        await set_dates(db_session, secret, dec(6), dec(8))  # now it would have to move
        near = await _scheduling.plan(db_session, cast.alex, changes)

        assert far == near
        assert [m.issue_ref for m in far.moves] == [a.display_key]
        assert [m.issue_ref for m in far.may_move] == [after.display_key]
        assert (far.hidden_affected, far.applicable, far.conflicts_remaining) == (True, True, ())
        assert secret.display_key not in repr(far) and "Quiet harbour" not in repr(far)

    async def test_the_token_stays_through_a_hidden_edit_but_the_apply_is_plan_changed(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(20), dec(22), private=True)
        await precedes(db_session, a, secret)
        changes = [Change(a.id, due=dec(10))]
        shown = await _scheduling.plan(db_session, cast.alex, changes)
        await set_dates(db_session, secret, dec(21), dec(23))  # still would not move
        assert (await _scheduling.plan(db_session, cast.alex, changes)).plan_token == shown.plan_token
        # A hidden edit after the last preview: same token, but the apply sees the hidden part changed.
        await set_dates(db_session, secret, dec(25), dec(26))
        with pytest.raises(PlanChangedError):
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, shown.plan_token)
        await db_session.rollback()
        await db_session.refresh(cast.alex)
        # A fresh preview (same token) applies: the hidden issue does not have to move.
        assert (await _scheduling.plan(db_session, cast.alex, changes)).plan_token == shown.plan_token
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, shown.plan_token)
        await db_session.commit()
        assert await reread(db_session, a, secret) == [(dec(1), dec(10)), (dec(25), dec(26))]

    async def test_a_hidden_follower_that_would_move_refuses_the_apply(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(6), dec(8), private=True)
        await precedes(db_session, a, secret)
        changes = [Change(a.id, due=dec(10))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        with pytest.raises(CascadeBlockedError) as caught:
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        assert caught.value.details == {"blocked": [], "hidden_blocked": True}
        await db_session.rollback()
        assert await reread(db_session, a, secret) == [(dec(1), dec(5)), (dec(6), dec(8))]

    async def test_a_hidden_predecessor_s_due_date_does_not_show_in_a_follower(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        b = await dated(db_session, cast, "Build", dec(6), dec(9))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(1), dec(3), private=True)
        await precedes(db_session, a, b)
        await precedes(db_session, secret, b)
        changes = [Change(a.id, due=dec(7))]
        early = await _scheduling.plan(db_session, cast.alex, changes)
        await set_dates(db_session, secret, dec(1), dec(14))  # would now decide where B starts
        late = await _scheduling.plan(db_session, cast.alex, changes)
        assert early == late
        assert [m.issue_ref for m in early.may_move] == [b.display_key]
        assert [m.issue_ref for m in early.moves] == [a.display_key]
        # Not reachable from A: the flag stays off, though B depends on it.
        assert early.hidden_affected is False

    async def test_a_parent_with_a_hidden_child_is_not_shown_with_new_dates(self, db_session, cast):
        parent = await dated(db_session, cast, "Launch", None, None)
        a = await dated(db_session, cast, "Design", dec(1), dec(5), parent=parent)
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(2), dec(4), private=True, parent=parent)
        changes = [Change(a.id, due=dec(7))]
        short = await _scheduling.plan(db_session, cast.alex, changes)
        await set_dates(db_session, secret, dec(2), dec(12))
        long = await _scheduling.plan(db_session, cast.alex, changes)
        assert short == long
        assert short.derived == ()
        assert [m.issue_ref for m in short.may_move] == [parent.display_key]
        assert short.hidden_affected is False  # a sibling is not moved by the change, so not reached

    async def test_a_closed_parent_reads_its_hidden_child_so_its_parent_s_follower_may_move(self, db_session, cast):
        """A closed issue passes no move on, but it is still derived from its children: a hidden
        grandchild can grow the open grandparent and push that one's follower."""
        top = await dated(db_session, cast, "Launch", None, None)
        done = await dated(db_session, cast, "Groundwork", None, None, parent=top)
        sibling = await dated(db_session, cast, "Design", dec(1), dec(5), parent=top)
        await dated(db_session, cast, "Quiet harbour plan", dec(1), dec(4), private=True, parent=done)
        follower = await dated(db_session, cast, "Review", dec(6), dec(8))
        await precedes(db_session, top, follower)
        closed = StatusFactory.build(name="SHD Done", position=9, category="closed")
        db_session.add(closed)
        await db_session.commit()
        done.status_id = closed.id
        await db_session.commit()

        plan = await _scheduling.plan(db_session, cast.alex, [Change(sibling.id, due=dec(7))])

        assert [m.issue_ref for m in plan.moves] == [sibling.display_key]
        assert {m.issue_ref for m in plan.may_move} >= {top.display_key, follower.display_key}
        assert plan.derived == ()


class TestApplyRefusals:
    async def test_a_refusal_for_a_visible_blocker_says_nothing_about_hidden_issues(self, db_session, cast):
        """With a blocker the preview showed, the refusal is the same whether a hidden issue would move."""
        await grant(db_session, cast.alex, cast.world.hidden, ["view_issues"])
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(6), dec(8), private=True)
        await precedes(db_session, a, other)
        await precedes(db_session, a, secret)
        changes, other_key = [Change(a.id, due=dec(10))], other.display_key
        refusals = []
        for secret_dates in ((dec(6), dec(8)), (dec(20), dec(22))):  # would move, would not
            await set_dates(db_session, secret, *secret_dates)
            plan = await _scheduling.plan(db_session, cast.alex, changes)
            with pytest.raises(CascadeBlockedError) as caught:
                await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
            refusals.append(caught.value.details)
            await db_session.rollback()
            await db_session.refresh(cast.alex)
            await db_session.refresh(secret)
        assert (
            refusals[0]
            == refusals[1]
            == {
                "blocked": [{"issue": other_key, "reason": "not_permitted"}],
                "hidden_blocked": False,
            }
        )

    async def _shift_case(self, db, cast, *, blocker: bool):
        """In shift mode an open hidden issue between A and Y makes a cycle with B; a closed one does not."""
        a = await dated(db, cast, "Design", dec(1), dec(2))
        b = await dated(db, cast, "Budget", dec(1), dec(2))
        secret = await dated(db, cast, "Quiet harbour plan", dec(4), dec(5), private=True)
        y = await dated(db, cast, "Review", dec(8), dec(9))
        await precedes(db, a, secret)
        await precedes(db, secret, y)
        await precedes(db, b, y)
        if blocker:
            await grant(db, cast.alex, cast.world.hidden, ["view_issues"])
            other = await dated(db, cast, "Manufacture", dec(4), dec(5), project=cast.world.hidden)
            await precedes(db, b, other)
        closed = StatusFactory.build(name=f"SHD Shut {blocker}", position=9, category="closed")
        db.add(closed)
        await db.commit()
        return [Change(a.id, start=dec(4), due=dec(5)), Change(b.id, due=dec(1))], secret, closed.id

    async def _refusal(self, db, cast, changes, token=None):
        if token is None:
            token = (await _scheduling.plan(db, cast.alex, changes, Mode.SHIFT)).plan_token
        try:
            await _scheduling.apply(db, cast.alex, changes, Mode.SHIFT, token)
        except AppError as exc:
            await db.rollback()
            await db.refresh(cast.alex)
            return exc.code, exc.details
        raise AssertionError("the apply went through")

    async def test_a_visible_blocker_refuses_before_a_hidden_cycle_could_show(self, db_session, cast):
        changes, secret, closed = await self._shift_case(db_session, cast, blocker=True)
        assert (await self._refusal(db_session, cast, changes, token="bogus"))[0] == "plan_changed"
        open_refusal = await self._refusal(db_session, cast, changes)
        await db_session.refresh(secret)
        secret.status_id = closed
        await db_session.commit()
        assert await self._refusal(db_session, cast, changes) == open_refusal
        assert open_refusal[0] == "cascade_blocked" and open_refusal[1]["hidden_blocked"] is False

    async def test_a_cycle_through_a_hidden_issue_reads_as_a_hidden_move(self, db_session, cast):
        changes, _secret, _closed = await self._shift_case(db_session, cast, blocker=False)
        assert await self._refusal(db_session, cast, changes) == (
            "cascade_blocked",
            {"blocked": [], "hidden_blocked": True},
        )


class TestTokenScope:
    async def test_an_edit_of_a_hidden_issue_that_does_not_change_its_dates_keeps_the_apply(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(20), dec(22), private=True)
        await precedes(db_session, a, secret)
        changes = [Change(a.id, due=dec(10))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        secret.subject = "Quiet harbour plan, second draft"
        await db_session.commit()
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, a) == [(dec(1), dec(10))]

    async def test_linking_a_visible_issue_to_a_hidden_one_leaves_the_token_alone(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(20), dec(22), private=True)
        bystander = await dated(db_session, cast, "Budget", dec(1), dec(3))
        await precedes(db_session, a, secret)
        changes = [Change(a.id, due=dec(10))]
        before = await _scheduling.plan(db_session, cast.alex, changes)
        await precedes(db_session, bystander, secret)  # loads the bystander through the hidden issue
        after = await _scheduling.plan(db_session, cast.alex, changes)
        assert before == after


class TestShiftMode:
    async def test_a_closed_or_an_open_hidden_follower_gives_the_same_preview(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(6), dec(9), private=True)
        after = await dated(db_session, cast, "Review", dec(10), dec(11))
        await precedes(db_session, a, secret)
        await precedes(db_session, secret, after)
        closed = StatusFactory.build(name="SHD Closed", position=9, category="closed")
        db_session.add(closed)
        await db_session.commit()
        changes = [Change(a.id, due=dec(8))]

        open_plan = await _scheduling.plan(db_session, cast.alex, changes, Mode.SHIFT)
        secret.status_id = closed.id
        await db_session.commit()
        closed_plan = await _scheduling.plan(db_session, cast.alex, changes, Mode.SHIFT)

        assert open_plan == closed_plan
        assert [m.issue_ref for m in open_plan.may_move] == [after.display_key]
        assert open_plan.hidden_affected is True
        # The real plan: a closed issue does not move, so the apply goes through and stops there.
        await _scheduling.apply(db_session, cast.alex, changes, Mode.SHIFT, closed_plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, a, secret, after) == [(dec(1), dec(8)), (dec(6), dec(9)), (dec(10), dec(11))]


class TestHiddenDigest:
    async def test_an_apply_whose_hidden_digest_expired_is_plan_changed(self, db_session, cast):
        from specivo.core.redis import get_redis
        from specivo.services import scheduling_tokens

        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(20), dec(22), private=True)
        await precedes(db_session, a, secret)
        changes = [Change(a.id, due=dec(10))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        await (await get_redis()).delete(scheduling_tokens._store_key(cast.alex.id, plan.plan_token))
        with pytest.raises(PlanChangedError):
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)

    async def test_without_valkey_the_apply_compares_the_visible_part_only(self, db_session, cast, monkeypatch):
        from redis.exceptions import ConnectionError as RedisConnectionError

        from specivo.services import scheduling_tokens

        async def down():
            raise RedisConnectionError("valkey is down")

        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(20), dec(22), private=True)
        await precedes(db_session, a, secret)
        changes = [Change(a.id, due=dec(10))]
        monkeypatch.setattr(scheduling_tokens, "get_redis", down)
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, a, secret) == [(dec(1), dec(10)), (dec(20), dec(22))]
