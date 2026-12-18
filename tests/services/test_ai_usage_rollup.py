"""The daily AI usage rollup stays equal to the entries on every write path.

A seeded random mix of writes (ingest one row or a batch, edit tokens,
amounts and keys, exclude and include, move to another person or project,
delete, a bulk price change), then the foreign keys' cascades (a deleted
subscription and billing account set NULL, a deleted project deletes its
entries), with the compactor folding the pending deltas now and then. After
each step the rollup plus its pending deltas must hold exactly the sums of
the counted entries (:func:`rollup_drift` compares every key and sum), and
the rollup alone too right after a compaction.

The world is the spend reports' (``test_ai_spend_reports``) with the prefix
``rl``; everything runs in the test's rolled-back transaction.
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import column, delete, insert, literal_column, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.models.ai_billing_account import AiBillingAccount
from specivo.models.ai_subscription import AiSubscription
from specivo.models.ai_usage_daily import AiUsageDaily
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.project import Project
from specivo.services.ai_usage_rollup import (
    compact_rollup,
    pending_deltas,
    rebuild_rollup,
    rollup_drift,
    usage_source,
)
from tests.services.test_ai_spend_reports import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_SEED = 20261217
_STEPS = 240
_EXACT = Decimal("0.00000001")


def _amount(rng: random.Random) -> Decimal:
    return (Decimal(rng.randint(0, 5_000_000)) * _EXACT * 100).quantize(_EXACT)


class _Writer:
    """Random writes against one world; each method is one write path."""

    def __init__(self, db: AsyncSession, w: World, accounts: list[AiBillingAccount], rng: random.Random) -> None:
        self.db, self.rng = db, rng
        # Plain ids: a bulk update expires every loaded object.
        self.people = [u.id for u in (w.alice, w.bob, w.mgr, w.carol)]
        self.projects = [w.p.id, w.q.id, None]
        self.subscription = w.subs["alice"].id
        self.accounts = [None, *(a.id for a in accounts)]
        self.ids: list[int] = []

    def _values(self) -> dict[str, Any]:
        rng = self.rng
        user = rng.choice(self.people)
        day = date(2026, 3, 1) + timedelta(days=rng.randint(0, 40))
        subscribed = rng.random() < 0.3
        api = None if rng.random() < 0.1 else _amount(rng)
        marginal = None if api is None or rng.random() < 0.1 else (Decimal(0) if subscribed else api)
        currency = rng.choice(["USD", "EUR"])
        long_context = {"input": rng.randint(0, 900), "output": rng.randint(0, 90)} if rng.random() < 0.3 else None
        return {
            "project_id": rng.choice(self.projects),
            "user_id": user,
            "reporter_user_id": user,
            "source": "manual",
            "attribution_method": "explicit",
            "tool_slug": rng.choice(["claude-code", "codex"]),
            "provider": rng.choice(["testlab", None]),
            "model": rng.choice(["lab-model-1", "lab-model-2", "lab-model-3"]),
            "usage_date": day,
            "request_count": rng.randint(0, 9),
            "input": rng.randint(0, 10_000),
            "output": rng.randint(0, 1_000),
            "cache_read": rng.randint(0, 50_000),
            "reasoning": rng.randint(0, 300),
            "long_context": long_context,
            "cost_type": "subscription" if subscribed else rng.choice(["api", "local", "unknown"]),
            "subscription_id": self.subscription if subscribed and rng.random() < 0.8 else None,
            "priced_at": datetime(day.year, day.month, day.day, tzinfo=UTC),
            "marginal_amount": marginal,
            "marginal_currency": currency if marginal is not None else None,
            "api_equivalent_amount": api,
            "api_equivalent_currency": currency if api is not None else None,
            "cost_basis": "calculated" if api is not None else "unpriced",
            "unattended": rng.random() < 0.2,
            "profile": rng.choice([None, "night"]),
            "payer": rng.choice(["employer", "employee", "unknown"]),
            "billing_account_id": rng.choice(self.accounts),
            "billing_method": rng.choice(["none", "record", "project_default"]),
            "route": rng.choice([None, "corp-gw"]),
            "git_branch": rng.choice([None, "main"]),
            "excluded_at": datetime(2026, 5, 1, tzinfo=UTC) if rng.random() < 0.1 else None,
        }

    async def ingest_one(self) -> None:
        row = AiUsageEntry(**self._values())
        self.db.add(row)
        await self.db.flush()
        self.ids.append(row.id)

    async def ingest_batch(self) -> None:
        """One INSERT statement of several rows, some sharing a key (the delta sums them)."""
        values = [self._values() for _ in range(self.rng.randint(2, 6))]
        values.append(dict(values[0]))
        ids = (await self.db.execute(insert(AiUsageEntry).values(values).returning(AiUsageEntry.id))).scalars()
        self.ids.extend(ids)

    async def _pick(self) -> AiUsageEntry | None:
        if not self.ids:
            return None
        return await self.db.get(AiUsageEntry, self.rng.choice(self.ids))

    async def edit(self) -> None:
        row = await self._pick()
        if row is None:
            return
        fresh = self._values()
        for name in self.rng.sample(
            [
                "input",
                "output",
                "cache_read",
                "long_context",
                "request_count",
                "model",
                "tool_slug",
                "usage_date",
                "unattended",
                "profile",
                "route",
                "git_branch",
            ],
            3,
        ):
            setattr(row, name, fresh[name])
        if self.rng.random() < 0.5:
            # Costs and their currencies move together (the money pair constraints).
            for name in (
                "marginal_amount",
                "marginal_currency",
                "api_equivalent_amount",
                "api_equivalent_currency",
                "cost_basis",
            ):
                setattr(row, name, fresh[name])
        await self.db.flush()

    async def exclude_or_include(self) -> None:
        row = await self._pick()
        if row is None:
            return
        row.excluded_at = None if row.excluded_at is not None else datetime(2026, 5, 2, tzinfo=UTC)
        await self.db.flush()

    async def reassign(self) -> None:
        row = await self._pick()
        if row is None:
            return
        if self.rng.random() < 0.5:
            row.user_id = self.rng.choice(self.people)
        else:
            row.project_id = self.rng.choice(self.projects)
        await self.db.flush()

    async def remove(self) -> None:
        row = await self._pick()
        if row is None:
            return
        self.ids.remove(row.id)
        await self.db.delete(row)
        await self.db.flush()

    async def price_change(self) -> None:
        """A bulk re-pricing of one model, the shape of the administrator's recomputation."""
        model = self.rng.choice(["lab-model-1", "lab-model-2", "lab-model-3"])
        factor = Decimal(self.rng.choice(["0.5", "1.25", "3"]))
        await self.db.execute(
            update(AiUsageEntry)
            .where(AiUsageEntry.model == model, AiUsageEntry.api_equivalent_amount.is_not(None))
            .values(api_equivalent_amount=AiUsageEntry.api_equivalent_amount * factor)
            .execution_options(synchronize_session=False)
        )
        self.db.expire_all()

    async def compact(self) -> None:
        """The beat task's fold, inside the same transaction: the rollup alone must match afterwards."""
        await self.db.flush()
        done = await compact_rollup(self.db)
        assert done is not None
        assert await pending_deltas(self.db) == 0

    async def resend_unchanged(self) -> None:
        """A reporter resending the same totals: an update that changes no sum."""
        row = await self._pick()
        if row is None:
            return
        await self.db.execute(
            update(AiUsageEntry)
            .where(AiUsageEntry.id == row.id)
            .values(revision=AiUsageEntry.revision + 1, comments="again")
            .execution_options(synchronize_session=False)
        )
        self.db.expire_all()


async def _accounts(db: AsyncSession, w: World) -> list[AiBillingAccount]:
    accounts = [
        AiBillingAccount(slug="rl-gateway", name="Gateway", kind="gateway", payer="employer"),
        AiBillingAccount(
            slug="rl-alice-key", name="Alice key", kind="api_key", payer="employee", owner_user_id=w.alice.id
        ),
    ]
    db.add_all(accounts)
    await db.flush()
    return accounts


async def _assert_in_step(db: AsyncSession, when: str) -> None:
    await db.flush()
    count, sample = await rollup_drift(db)
    assert count == 0, (when, sample)


async def test_random_writes_keep_the_rollup_equal_to_the_entries(db_session: AsyncSession) -> None:
    db = db_session
    w = await build_world(db, "rl")
    accounts = await _accounts(db, w)
    writer = _Writer(db, w, accounts, random.Random(_SEED))
    steps = [
        (writer.ingest_one, 6),
        (writer.ingest_batch, 2),
        (writer.edit, 3),
        (writer.exclude_or_include, 2),
        (writer.reassign, 2),
        (writer.remove, 2),
        (writer.price_change, 1),
        (writer.resend_unchanged, 1),
        (writer.compact, 1),
    ]
    actions = [action for action, weight in steps for _ in range(weight)]
    for step in range(_STEPS):
        action = writer.rng.choice(actions)
        await action()
        if step % 20 == 19:
            await _assert_in_step(db, f"step {step} ({action.__name__})")
    await _assert_in_step(db, "end of the mix")
    assert len(writer.ids) > 50
    await writer.compact()
    await _assert_in_step(db, "compacted")
    assert await db.scalar(select(AiUsageDaily.id).limit(1)) is not None

    # The foreign keys' own writes: SET NULL from a deleted plan and billing account, CASCADE from a project.
    await db.execute(delete(AiSubscription).where(AiSubscription.id == writer.subscription))
    await _assert_in_step(db, "subscription deleted")
    await db.execute(delete(AiBillingAccount).where(AiBillingAccount.id == writer.accounts[1]))
    await _assert_in_step(db, "billing account deleted")
    await db.execute(delete(Project).where(Project.id == writer.projects[1]))
    await _assert_in_step(db, "project deleted")
    db.expire_all()

    # Every entry gone: so is every row of the world's keys.
    await db.execute(delete(AiUsageEntry).where(AiUsageEntry.user_id.in_(writer.people)))
    await _assert_in_step(db, "all deleted")
    await writer.compact()
    await _assert_in_step(db, "all deleted, compacted")
    left = await db.scalar(select(AiUsageDaily.id).where(AiUsageDaily.user_id.in_(writer.people)))
    assert left is None


async def test_an_unchanged_resend_writes_nothing_to_the_rollup(db_session: AsyncSession) -> None:
    db = db_session
    w = await build_world(db, "rn")
    writer = _Writer(db, w, [], random.Random(_SEED + 1))
    row = AiUsageEntry(**{**writer._values(), "excluded_at": None})
    db.add(row)
    await db.flush()
    writer.ids.append(row.id)
    await writer.compact()
    # Where the rollup row is stored: any update of it writes a new version elsewhere (a new ctid).
    version: Any = (
        select(literal_column("ctid::text"))
        .select_from(AiUsageDaily)
        .where(AiUsageDaily.user_id == row.user_id, AiUsageDaily.usage_date == row.usage_date)
    )
    before = await db.scalar(version)
    assert before is not None
    await writer.resend_unchanged()
    assert await pending_deltas(db) == 0
    await writer.compact()
    assert await db.scalar(version) == before
    await _assert_in_step(db, "resent")


async def test_rebuild_restores_a_drifted_rollup(db_session: AsyncSession) -> None:
    db = db_session
    w = await build_world(db, "rr")
    writer = _Writer(db, w, [], random.Random(_SEED + 2))
    for _ in range(12):
        await writer.ingest_one()
    await writer.compact()
    await writer.ingest_one()  # one pending delta, dropped and counted again by the rebuild
    await db.execute(update(AiUsageDaily).values(entries=AiUsageDaily.entries + 1))
    count, _sample = await rollup_drift(db)
    assert count > 0
    await rebuild_rollup(db)
    assert await pending_deltas(db) == 0
    await _assert_in_step(db, "rebuilt")


async def test_unprovable_conditions_read_the_entries() -> None:
    """Fail closed: raw text, a column without a table and an alias of the entries never reach the rollup."""
    day = AiUsageEntry.usage_date >= date(2026, 3, 1)
    assert usage_source([day, AiUsageEntry.excluded_at.is_(None)]).rollup is True
    other = aliased(AiUsageEntry)
    unprovable: list[Any] = [
        text("issue_id IS NULL"),
        literal_column("issue_id").is_(None),
        column("reporter_user_id") == 1,
        other.user_id == 1,
        AiUsageEntry.user_id.in_(select(other.user_id).where(other.issue_id.is_(None))),
        AiUsageEntry.user_id.in_(select(AiUsageEntry.user_id).where(AiUsageEntry.git_branch == "main")),
    ]
    for condition in unprovable:
        assert usage_source([day, condition]).rollup is False, condition
        assert usage_source([day], [condition]).rollup is False, condition
