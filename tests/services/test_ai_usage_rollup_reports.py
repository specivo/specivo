"""The budget check, the spend reports and their charts read the same numbers from the rollup as from the entries.

The world of ``test_ai_spend_billing_reports`` (prefix ``rq``: billing
accounts, reimbursable shares, subscriptions) plus a seeded random set of
entries over March and April 2026, in USD and EUR, some excluded, with
amounts at the eighth decimal so any change of the rounding grain would show,
and EUR rates on some days only (so some amounts stay unconverted).

Every read runs twice: with :func:`rollup_reads` off, which is the previous
implementation (one grouped query over the entries at the day x user x plan
grain), and with it on (the default). The results must be identical, and the
statements show which table each path read.

Each test runs over three states of the rollup: every write still a pending
delta (the compactor has not run), everything compacted, and compacted then
changed again (edits, exclusions, moves and deletions whose negative deltas
are pending against compacted rows).
"""

from __future__ import annotations

import dataclasses
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_spend_budget import AiSpendBudget
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.services import acting_principal
from specivo.services.ai_spend_budget_service import AiSpendBudgetService
from specivo.services.ai_spend_report_service import AiSpendReportService, ReportFilters, ReportRow, SpendReport
from specivo.services.ai_usage_chart_service import AiUsageChartService
from specivo.services.ai_usage_rollup import compact_rollup, pending_deltas, rollup_drift, rollup_reads, usage_source
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory
from tests.services.test_ai_spend_billing_reports import Billing, build_billing
from tests.services.test_ai_spend_reports import rate

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_SEED = 1217
_ENTRIES = 400
_EXACT = Decimal("0.00000001")
MARCH_1, MARCH_31, APRIL_30 = date(2026, 3, 1), date(2026, 3, 31), date(2026, 4, 30)
#: The date presets as fixed ranges: this month, 30 days, 7 days, last month.
RANGES = (
    (MARCH_1, MARCH_31),
    (date(2026, 3, 2), MARCH_31),
    (date(2026, 3, 25), MARCH_31),
    (date(2026, 4, 1), APRIL_30),
)


async def _change_some(db: AsyncSession, rng: random.Random, users: list[int]) -> None:
    """Edits, exclusions, moves and deletions of a seeded sample: pending deltas against compacted rows."""
    ids = list(await db.scalars(select(AiUsageEntry.id).order_by(AiUsageEntry.id)))
    for entry_id in rng.sample(ids, 120):
        roll = rng.random()
        if roll < 0.25:
            await db.execute(delete(AiUsageEntry).where(AiUsageEntry.id == entry_id))
            continue
        values: dict[str, Any]
        if roll < 0.45:
            values = {"input": rng.randint(0, 9000), "request_count": rng.randint(0, 5)}
        elif roll < 0.6:
            values = {"excluded_at": None if rng.random() < 0.5 else datetime(2026, 5, 3, tzinfo=UTC)}
        elif roll < 0.8:
            values = {"user_id": rng.choice(users), "usage_date": MARCH_1 + timedelta(days=rng.randint(0, 60))}
        else:
            values = {"model": rng.choice(["lab-model-1", "lab-model-2", "lab-model-3"])}
        await db.execute(update(AiUsageEntry).where(AiUsageEntry.id == entry_id).values(**values))
    # The loaded entries are stale now; the world's other objects are not (and stay loaded).
    for obj in [o for o in db.identity_map.values() if isinstance(o, AiUsageEntry)]:
        db.expunge(obj)


@pytest_asyncio.fixture(params=["pending", "compacted", "compacted_then_changed"])
async def world(db_session: AsyncSession, request: pytest.FixtureRequest) -> Billing:
    db = db_session
    b = await build_billing(db, "rq")
    w = b.w
    rng = random.Random(_SEED)
    people = [w.alice, w.bob, w.mgr, w.carol]
    people_ids = [u.id for u in people]
    accounts = [None, b.gateway.id, b.alice_key.id, b.alice_max.id, b.mgr_key.id]
    for _ in range(_ENTRIES):
        user = rng.choice(people)
        day = MARCH_1 + timedelta(days=rng.randint(0, 60))
        subscribed = user in (w.alice, w.bob) and rng.random() < 0.4
        sub = w.subs["alice" if user is w.alice else "bob"] if subscribed else None
        currency = rng.choice(["USD", "USD", "EUR"])
        api = None if rng.random() < 0.08 else (Decimal(rng.randint(1, 900_000_000)) * _EXACT).quantize(_EXACT)
        marginal = None if api is None else (Decimal(0) if subscribed else api)
        project = rng.choice([w.p, w.q, None])
        db.add(
            AiUsageEntry(
                project_id=project.id if project else None,
                issue_id=rng.choice([w.public_issue.id, w.private_issue.id, None]) if project is w.p else None,
                user_id=user.id,
                reporter_user_id=user.id,
                source="manual",
                attribution_method="explicit",
                tool_slug=rng.choice(["claude-code", "codex"]),
                provider=rng.choice(["testlab", "otherlab"]),
                model=rng.choice(["lab-model-1", "lab-model-2"]),
                usage_date=day,
                request_count=rng.randint(0, 5),
                input=rng.randint(0, 9000),
                output=rng.randint(0, 900),
                long_context={"input": rng.randint(1, 99)} if rng.random() < 0.2 else None,
                cost_type="subscription" if subscribed else rng.choice(["api", "free"]),
                subscription_id=sub.id if sub else None,
                priced_at=datetime(day.year, day.month, day.day, tzinfo=UTC),
                marginal_amount=marginal,
                marginal_currency=currency if marginal is not None else None,
                api_equivalent_amount=api,
                api_equivalent_currency=currency if api is not None else None,
                cost_basis="calculated" if api is not None else "unpriced",
                git_branch=rng.choice([None, "main"]),
                unattended=rng.random() < 0.2,
                profile=rng.choice([None, "night"]),
                payer=rng.choice(["employer", "employee", "unknown"]),
                billing_account_id=rng.choice(accounts),
                billing_method=rng.choice(["none", "record", "project_default"]),
                route=rng.choice([None, "corp-gw"]),
                excluded_at=datetime(2026, 5, 1, tzinfo=UTC) if rng.random() < 0.07 else None,
            )
        )
    await db.flush()
    for n in range(1, 21):
        await rate(db, date(2026, 3, n), "EUR", "USD", f"1.0{n:02d}5")
    db.add(AiSpendBudget(billing_account_id=b.gateway.id, amount_amount=Decimal("50"), amount_currency="USD"))
    db.add(AiSpendBudget(billing_account_id=b.alice_key.id, amount_amount=Decimal("40"), amount_currency="EUR"))
    await db.commit()
    assert await pending_deltas(db) > 0
    if request.param != "pending":
        done = await compact_rollup(db)
        assert done is not None and done.moved > 0
        assert await pending_deltas(db) == 0
    if request.param == "compacted_then_changed":
        await _change_some(db, rng, people_ids)
        assert await pending_deltas(db) > 0
    await db.commit()
    count, sample = await rollup_drift(db)
    assert count == 0, sample
    clear_role_cache(db)
    return b


@asynccontextmanager
async def _statements(db: AsyncSession) -> AsyncIterator[list[str]]:
    """The SQL the block runs on *db*'s connection."""
    seen: list[str] = []
    connection = (await db.connection()).sync_connection
    assert connection is not None

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        seen.append(statement)

    event.listen(connection, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(connection, "before_cursor_execute", record)


def _summary(summary: Any) -> Any:
    if summary is None:
        return None
    return (
        summary.currency,
        summary.total,
        summary.converted_count,
        sorted(map(repr, summary.unconverted)),
        sorted(map(repr, summary.rates_used)),
    )


def _row(row: ReportRow) -> Any:
    return (
        sorted(row.key.items(), key=repr),
        row.period,
        row.seat_only,
        sorted(row.labels.items()),
        row.entries,
        row.unpriced_entries,
        row.request_count,
        sorted(row.tokens.items()),
        *(
            _summary(getattr(row, m))
            for m in (
                "marginal",
                "api_equivalent",
                "seat_allocated",
                "seat_unallocated",
                "total_spend",
                "seat_api",
                "reimbursable",
            )
        ),
        row.leverage,
        row.active_seconds,
        row.wall_seconds,
        row.measured_entries,
    )


def _report(report: SpendReport) -> Any:
    return (
        report.scope,
        report.period,
        report.currency,
        report.seat_cost_shown,
        report.unallocated_shown,
        report.reimbursable_shown,
        sorted((_row(r) for r in report.rows), key=repr),
        _row(report.totals),
        [_row(r) for r in report.payer_totals],
        report.unpriced_models,
        report.agent_time_versions,
    )


async def _both(db: AsyncSession, read: Any, *, rollup: bool | None = True) -> Any:
    """``(old, new)`` results of *read*; *rollup* True / False: the new path must / must not read the rollup."""
    with rollup_reads(False):
        async with _statements(db) as old_sql:
            old = await read()
    async with _statements(db) as new_sql:
        new = await read()
    assert not any("ai_usage_daily" in s for s in old_sql)
    if rollup is not None:
        assert any("ai_usage_daily" in s for s in new_sql) is rollup, new_sql
    return old, new


_svc = AiSpendReportService()


async def test_budget_check_reads_the_rollup_and_measures_the_same(db_session: AsyncSession, world: Billing) -> None:
    db = db_session
    for currency in ("USD", "EUR"):
        for first, last in RANGES:

            async def read(first: date = first, last: date = last, currency: str = currency) -> Any:
                return _report(await _svc.budget_spend(db, date_from=first, date_to=last, currency=currency))

            old, new = await _both(db, read)
            assert old == new, (currency, first, last)
    budgets = AiSpendBudgetService()

    async def progress() -> Any:
        found, _total = await budgets.list_all(db)
        return {k: dataclasses.astuple(v) for k, v in (await budgets.progress(db, found, today=MARCH_31)).items()}

    old, new = await _both(db, progress)
    assert old == new
    assert any(p[4][0] > 0 for p in new.values())  # the spend (a Money, as a tuple)


_INSTANCE_CASES: list[dict[str, Any]] = [
    {"group_by": ("user",)},
    {"group_by": ("project",)},
    {"group_by": ("model",), "period": "week"},
    {"group_by": ("provider", "tool"), "period": "day"},
    {"group_by": ("billing_account",)},
    {"group_by": ("payer", "cost_type")},
    {"group_by": ("attended", "profile", "route")},
    {"group_by": (), "include_seat_cost": False},
    {"group_by": ("user",), "filters": ReportFilters(payer="employee")},
    {"group_by": ("project",), "filters": ReportFilters(organization=True)},
    {"group_by": ("user",), "filters": ReportFilters(cost_type="subscription")},
    {"group_by": ("model",), "filters": ReportFilters(provider="testlab", unattended=False)},
    {"group_by": ("user",), "sort": "spend", "currency": "EUR"},
]


async def test_instance_reports_read_the_rollup_and_match(db_session: AsyncSession, world: Billing) -> None:
    db = db_session
    for case in _INSTANCE_CASES:
        for first, last in RANGES:
            kw = {"currency": "USD", "with_agent_time": False, **case}

            async def read(first: date = first, last: date = last, kw: dict[str, Any] = kw) -> Any:
                return _report(await _svc.report(db, world.w.admin, project=None, date_from=first, date_to=last, **kw))

            old, new = await _both(db, read)
            assert old == new, (case, first, last)


async def test_issue_and_branch_groupings_stay_on_the_entries_and_match(
    db_session: AsyncSession, world: Billing
) -> None:
    db = db_session
    for group_by in (("issue",), ("branch", "user"), ("version",)):

        async def read(group_by: tuple[str, ...] = group_by) -> Any:
            return _report(
                await _svc.report(
                    db, world.w.admin, project=None, date_from=MARCH_1, date_to=MARCH_31, group_by=group_by
                )
            )

        old, new = await _both(db, read, rollup=None)
        assert old == new, group_by


async def test_project_reports_match_for_every_kind_of_viewer(db_session: AsyncSession, world: Billing) -> None:
    """The manager reads everything (rollup); alice her own, which is also what she reported (the reporter is no key
    of the rollup), and carol all but a private issue: both read the entries."""
    db = db_session
    w = world.w
    for viewer, rollup in ((w.mgr, True), (w.alice, False), (w.carol, False)):
        for group_by in (("user",), ("model", "payer")):

            async def read(viewer: Any = viewer, group_by: tuple[str, ...] = group_by) -> Any:
                clear_role_cache(db)
                return _report(
                    await _svc.report(db, viewer, project=w.p, date_from=MARCH_1, date_to=MARCH_31, group_by=group_by)
                )

            # The agent time stays on the entries, so the rollup is only part of what is read.
            old, new = await _both(db, read, rollup=rollup)
            assert old == new, (viewer.login, group_by)


async def test_reimbursable_and_holder_reports_match(db_session: AsyncSession, world: Billing) -> None:
    db = db_session
    w = world.w

    async def reimbursable() -> Any:
        return _report(
            await _svc.report(
                db,
                w.admin,
                project=None,
                date_from=MARCH_1,
                date_to=MARCH_31,
                group_by=("billing_account",),
                filters=ReportFilters(user_id=w.alice.id),
            )
        )

    old, new = await _both(db, reimbursable)
    assert old == new
    assert new[5]  # reimbursable shown

    async def holder() -> Any:
        return _report(
            await _svc.holder_entry_spend(
                db, w.alice, date_from=MARCH_1, date_to=MARCH_31, filters=ReportFilters(user_id=w.alice.id)
            )
        )

    old, new = await _both(db, holder, rollup=None)
    assert old == new


async def test_charts_and_drill_facts_match(db_session: AsyncSession, world: Billing) -> None:
    db = db_session
    w = world.w
    charts = AiUsageChartService()
    for project, bucket in ((None, None), (None, "week"), (w.p, None)):

        async def read(project: Any = project, bucket: Any = bucket) -> Any:
            out = await charts.report_charts(
                db,
                w.admin,
                project=project,
                date_from=MARCH_1,
                date_to=APRIL_30,
                currency="USD",
                bucket=bucket,
            )
            return dataclasses.asdict(out)

        old, new = await _both(db, read)
        assert old == new, (project, bucket)

    for dim in ("model", "billing_account", "issue", None):

        async def facts(dim: Any = dim) -> Any:
            found = await _svc.drill_facts(
                db,
                w.admin,
                project=None,
                date_from=MARCH_1,
                date_to=MARCH_31,
                filters=ReportFilters(),
                dim=dim,
                users=[w.alice.id, w.bob.id],
            )
            return dataclasses.asdict(found)

        old, new = await _both(db, facts, rollup=None)
        assert old == new, dim


async def test_an_agent_viewer_and_a_limited_key_read_the_entries(db_session: AsyncSession, world: Billing) -> None:
    """Their visibility names the reporter or the reporting key, which the rollup does not hold."""
    db = db_session
    w = world.w
    agent = ServiceAccountFactory.build(login="rq_agent", status="active", is_admin=True, works_for_id=w.alice.id)
    db.add(agent)
    await db.flush()

    async def source_of(viewer: Any) -> bool:
        clear_role_cache(db)
        conditions = await _svc.conditions(db, viewer, None, MARCH_1, MARCH_31, ReportFilters())
        return usage_source(conditions).rollup

    assert await source_of(w.admin) is True
    # An administrator agent working for a person who is not one reads what she reads.
    with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=w.alice.id)):
        assert await source_of(agent) is False
    # An administrator authenticated with a key limited to one project (and the unassigned entries it reported).
    with bound_scope(ProjectScope(frozenset({w.p.id}), key_id=987_654)):
        assert await source_of(w.admin) is False

        # A project report within the key's projects: the manager sees all of it, the rollup can answer.
        async def limited() -> Any:
            clear_role_cache(db)
            return _report(
                await _svc.report(db, w.mgr, project=w.p, date_from=MARCH_1, date_to=MARCH_31, group_by=("user",))
            )

        old, new = await _both(db, limited, rollup=None)
        assert old == new


async def test_a_report_on_the_entries_reads_them_once(
    db_session: AsyncSession, world: Billing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Usage and seat rows come from one grouped query at the seat grain when the rollup cannot answer or is off."""
    from specivo.services import ai_spend_report_service as module

    calls: list[dict[str, Any]] = []
    real = module._group_sums

    async def counted(session: AsyncSession, conditions: Any, keys: dict[str, Any], laterals: Any) -> Any:
        calls.append(keys)
        return await real(session, conditions, keys, laterals)

    monkeypatch.setattr(module, "_group_sums", counted)
    db = db_session
    w = world.w

    async def read(group_by: tuple[str, ...]) -> None:
        await _svc.report(
            db, w.admin, project=None, date_from=MARCH_1, date_to=MARCH_31, group_by=group_by, with_agent_time=False
        )

    for group_by, rollup in ((("branch",), True), (("user",), False), (("issue", "model"), True)):
        calls.clear()
        with rollup_reads(rollup):
            await read(group_by)
        assert len(calls) == 1, (group_by, rollup)
        assert "subscription_id" in calls[0]  # the seat grain
