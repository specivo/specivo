"""Tokens and cost per subagent: a thread's breakdown of its client session's usage.

The reporter's per-thread tokens by model (``agent_work_activities.thread_usage``)
are priced with the session's usage entries of the same day and model: the
entry's amount shared out by the thread's part of its tokens, weighted per
token class by the entry's price. Subagents never add up to more than the
session's usage in any currency, a subscription entry gives a marginal zero
and its API-equivalent value, and the reader sees only what the AI usage
rules let them see.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.money import Money
from specivo.models.ai_model_price import AiModelPrice
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services import agent_work_session_reads as reads
from specivo.services.agent_session_figures import SessionFigures, figures_for
from specivo.services.agent_session_usage import usage_by_session
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import UserFactory
from tests.integration.agent_tree_world import Built, TreeWorld, build_tree_world, client_session, thread_id, usage_item

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@pytest_asyncio.fixture
async def tw(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_tree_world(db_session, "ATU", issues=4)
    clear_role_cache(db_session)


async def _figures(db: AsyncSession, tw: TreeWorld, viewer: User) -> tuple[reads.TreePage, SessionFigures]:
    page = await reads.list_for_project(db, tw.p, viewer)
    figures = await figures_for(db, viewer, tw.p, [m for tree in page.trees for m in tree.members])
    return page, figures


def _member(page: reads.TreePage, row_id: int) -> reads.Member:
    return next(m for tree in page.trees for m in tree.members if m.id == row_id)


async def _session(
    db: AsyncSession, tw: TreeWorld, fields: dict[str, dict[str, object]], n: int = 2, *, one_group: bool = True
) -> Built:
    """A main thread on issue 0 and *n* subagents on issue 1 (one entry each issue: 1000 in, 100 out, 0.25 USD).

    With *one_group* the main thread's entry is of another model, so the subagents' model has one entry.
    """
    built = await client_session(
        db,
        tw,
        "atu-session",
        main_issues=[tw.issues[0]],
        subagents=[(thread_id(k), tw.issues[1]) for k in range(n)],
        thread_fields=fields,
    )
    if one_group:
        built.entries[tw.issues[0].id].model = "lab-model-main"
        await db.commit()
    return built


async def test_a_thread_costs_its_share_of_the_entry_by_tokens_without_a_price(
    db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _session(db_session, tw, {thread_id(0): {"thread_usage": [usage_item(input=500, output=50)]}})
    page, figures = await _figures(db_session, tw, tw.manager)

    part = figures.usage_breakdown_of(_member(page, built.subagents[thread_id(0)].id))
    assert part is not None
    assert part.tokens == 550 and part.requests == 1 and part.models == ["lab-model-1"]
    assert part.spend == [Money(Decimal("0.125"), "USD")]
    assert part.api_equivalent == [Money(Decimal("0.125"), "USD")]
    # A subagent without usage by model, and the main row, have no breakdown.
    assert figures.usage_breakdown_of(_member(page, built.subagents[thread_id(1)].id)) is None
    assert figures.usage_breakdown_of(_member(page, built.main.id)) is None


async def test_the_entrys_price_weighs_each_token_class(db_session: AsyncSession, tw: TreeWorld) -> None:
    built = await _session(db_session, tw, {thread_id(0): {"thread_usage": [usage_item(input=500)]}})
    price = AiModelPrice(
        provider="testlab",
        model="lab-model-1",
        currency_code="USD",
        input=Decimal("1"),
        output=Decimal("10"),
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        source="admin",
    )
    db_session.add(price)
    await db_session.flush()
    built.entries[tw.issues[1].id].price_id = price.id
    await db_session.commit()

    page, figures = await _figures(db_session, tw, tw.manager)

    part = figures.usage_breakdown_of(_member(page, built.subagents[thread_id(0)].id))
    # The entry: 1000 input at 1 and 100 output at 10 weigh 2000; the thread's 500 input weigh 500: a quarter.
    assert part is not None and part.spend == [Money(Decimal("0.0625"), "USD")]


async def test_two_currencies_stay_two_amounts_and_never_exceed_the_session(
    db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await client_session(
        db_session,
        tw,
        "atu-two",
        main_issues=[tw.issues[0]],
        subagents=[(thread_id(0), tw.issues[1]), (thread_id(1), tw.issues[2])],
        thread_fields={
            thread_id(0): {"thread_usage": [usage_item(input=1500, output=100)]},
            thread_id(1): {"thread_usage": [usage_item(input=1500, output=100)]},
        },
    )
    eur = built.entries[tw.issues[2].id]
    eur.marginal_amount, eur.marginal_currency = Decimal("0.40"), "EUR"
    eur.api_equivalent_amount, eur.api_equivalent_currency = Decimal("0.40"), "EUR"
    await db_session.commit()

    page, figures = await _figures(db_session, tw, tw.manager)

    parts = [figures.usage_breakdown_of(_member(page, row.id)) for row in built.subagents.values()]
    assert all(p is not None for p in parts)
    key = (tw.agent.id, "atu-two")
    totals = (await usage_by_session(db_session, tw.manager, [key], tw.p))[key]
    session_spend = {m.currency: m.amount for m in totals.spend}
    assert set(session_spend) == {"USD", "EUR"}
    for currency, amount in session_spend.items():
        said = sum(m.amount for p in parts if p is not None for m in p.spend if m.currency == currency)
        assert Decimal(0) < said <= amount, currency
    # 3000 input tokens said against 3000 held (the main thread's entry on issue 0 is of the same day and model).
    assert sum(p.tokens for p in parts if p is not None) <= 3300


async def test_threads_saying_more_than_the_entries_are_scaled_down_alike(
    db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _session(
        db_session,
        tw,
        {
            thread_id(0): {"thread_usage": [usage_item(input=800, output=80)]},
            thread_id(1): {"thread_usage": [usage_item(input=800, output=80)]},
        },
    )
    page, figures = await _figures(db_session, tw, tw.manager)

    parts = [figures.usage_breakdown_of(_member(page, row.id)) for row in built.subagents.values()]
    assert [p.tokens for p in parts if p is not None] == [550, 550]
    assert sum(m.amount for p in parts if p is not None for m in p.spend) <= Decimal("0.25")
    assert [p.spend for p in parts if p is not None] == [[Money(Decimal("0.125"), "USD")]] * 2


async def test_a_subscription_entry_gives_a_marginal_zero_and_its_api_equivalent(
    db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _session(db_session, tw, {thread_id(0): {"thread_usage": [usage_item(input=500, output=50)]}})
    entry = built.entries[tw.issues[1].id]
    entry.cost_type, entry.marginal_amount = "subscription", Decimal("0")
    await db_session.commit()

    page, figures = await _figures(db_session, tw, tw.manager)

    part = figures.usage_breakdown_of(_member(page, built.subagents[thread_id(0)].id))
    assert part is not None
    assert part.spend == [Money(Decimal("0"), "USD")]
    assert part.api_equivalent == [Money(Decimal("0.125"), "USD")]


async def test_a_model_without_a_visible_entry_shows_no_tokens(db_session: AsyncSession, tw: TreeWorld) -> None:
    built = await _session(
        db_session,
        tw,
        {thread_id(0): {"thread_usage": [usage_item("lab-model-unseen", input=900), usage_item(input=100)]}},
    )
    page, figures = await _figures(db_session, tw, tw.manager)

    part = figures.usage_breakdown_of(_member(page, built.subagents[thread_id(0)].id))
    assert part is not None and part.tokens == 100 and part.models == ["lab-model-1"]


async def test_excluded_entries_hold_no_share(db_session: AsyncSession, tw: TreeWorld) -> None:
    built = await _session(db_session, tw, {thread_id(0): {"thread_usage": [usage_item(input=500)]}}, one_group=False)
    built.entries[tw.issues[0].id].excluded_at = datetime.now(UTC)
    await db_session.commit()

    page, figures = await _figures(db_session, tw, tw.manager)

    part = figures.usage_breakdown_of(_member(page, built.subagents[thread_id(0)].id))
    # The excluded entry on issue 0 is out of the totals, so the share is of the entry on issue 1 only: 500 of
    # its 1100 tokens (no price: every token weighs alike).
    assert part is not None and part.spend == [Money(Decimal("0.11363636"), "USD")]


async def test_a_reader_with_own_ai_usage_visibility_sees_no_cost_of_another_account(
    db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _session(db_session, tw, {thread_id(0): {"thread_usage": [usage_item(input=500)]}})
    own = Role(
        name="ATU Own",
        permissions=["view_issues", "manage_project", "view_ai_usage"],
        builtin=0,
        issues_visibility="all",
        ai_usage_visibility="own",
    )
    reader = UserFactory.build(login="atu_own_reader", status="active")
    db_session.add_all([own, reader])
    await db_session.flush()
    member = Member(user_id=reader.id, project_id=tw.p.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=own.id))
    await db_session.commit()
    clear_role_cache(db_session)

    page, figures = await _figures(db_session, tw, reader)

    # The subagent is listed (its issue is visible), but its activity and the entries are another account's.
    sub = _member(page, built.subagents[thread_id(0)].id)
    assert figures.usage_breakdown_of(sub) is None and figures.thread_time(sub) is None
    assert figures.thread_usage == {}


async def test_the_breakdowns_cost_one_query_whatever_the_page(db_session: AsyncSession, tw: TreeWorld) -> None:
    from sqlalchemy import event

    for n in range(3):
        await client_session(
            db_session,
            tw,
            f"atu-q{n}",
            main_issues=[tw.issues[0]],
            subagents=[(thread_id(100 * n + k), tw.issues[1]) for k in range(4)],
            thread_fields={thread_id(100 * n + k): {"thread_usage": [usage_item(input=10)]} for k in range(4)},
        )
    page = await reads.list_for_project(db_session, tw.p, tw.manager)
    members = [m for tree in page.trees for m in tree.members]
    seen: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if "ai_model_prices" in statement:
            seen.append(statement)

    engine = db_session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    try:
        figures = await figures_for(db_session, tw.manager, tw.p, members)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(seen) == 1
    assert len(figures.thread_usage) == 12
