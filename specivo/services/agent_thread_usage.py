"""Tokens and cost per subagent: a thread's share of its client session's usage, priced from the usage entries.

The reporter sends each thread's tokens by model with its work activity (the
optional record field ``models``, stored as ``agent_work_activities.thread_usage``).
Usage entries stay the ledger: a thread's figure is a **breakdown** of the
session's usage, never added to it.

Pricing
-------
A thread's tokens of one model on one UTC day are priced with the usage
entries of its client session of that day and model (every issue segment):
each entry group's amount is shared out by the thread's part of that
group's tokens, weighted per token class by the price the entry was priced
with (``price_id``). Where the price has no rate for a class its tokens weigh
nothing (the entry's amount does not hold them either); an entry without a
price weighs every token alike. Long-context tokens weigh at the base rate
of their class: a thread's tokens are not split by tier, and the weights only
share out one entry group's amount, so this never moves a figure past it.
So a thread costs "its tokens times the
entry's amount per token, per token class where the pricing has it", in the
entry's currency: a subscription entry gives a marginal zero and its
API-equivalent value, and two currencies stay two amounts.

Never above the parent
----------------------
Per day, model and token class, the threads' tokens are capped at the
entries' tokens the reader may see: when the threads of a session add up to
more (a reporter fault, or entries on issues the reader cannot see), every
thread's tokens of that class are scaled down alike. Shares are therefore at
most one in total, and amounts are rounded down to eight places, so the
threads of a session never add up to more than the session's totals in any
currency. They may add up to less (a thread that was not reported).

Visibility: the entries are read under the same rules as the session's own
usage (``agent_work_session_reads.activity_where``: the project, the AI usage
rules, no entry of an issue the reader cannot see, no excluded entry).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.agent_activity_ingest import MODEL_TOKEN_CLASSES
from specivo.core.ai_pricing import ModelPrice
from specivo.core.money import Money
from specivo.models.ai_model_price import AiModelPrice
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import agent_work_session_reads as reads

#: Amounts of a breakdown are rounded down to the scale of stored amounts, so they never add up past the entries.
AMOUNT_PLACES = Decimal("0.00000001")

#: One price group: ``(user id, client session id, day, model)``.
GroupKey = tuple[int, str, date, str]

_PRICE_COLUMNS: tuple[str, ...] = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read", "reasoning")


@dataclass
class ThreadUsage:
    """One thread's tokens and cost: its breakdown of the client session's usage."""

    tokens: int = 0
    #: Marginal spend per currency (zero for a subscription entry).
    spend: list[Money] = field(default_factory=list)
    #: API-equivalent value per currency.
    api_equivalent: list[Money] = field(default_factory=list)
    models: list[str] = field(default_factory=list)


@dataclass
class _EntryGroup:
    """Entries of one price group with one price and currency pair: tokens, amounts and rates."""

    tokens: dict[str, int]
    marginal: Money | None
    api_equivalent: Money | None
    #: Weight of one token of each class (the price's rate; 1 for an entry without a price).
    rates: dict[str, Decimal]

    def weight(self, shares: Mapping[str, Decimal]) -> Decimal:
        """The part of this group's amount that *shares* (a share of each class's tokens, 0 to 1) hold."""
        total = sum((Decimal(self.tokens[c]) * self.rates[c] for c in MODEL_TOKEN_CLASSES), Decimal(0))
        if not total:
            return Decimal(0)
        held = sum(
            (shares.get(c, Decimal(0)) * Decimal(self.tokens[c]) * self.rates[c] for c in MODEL_TOKEN_CLASSES),
            Decimal(0),
        )
        return held / total


def _rates(price: Any) -> dict[str, Decimal]:
    """Per-class weights from a joined price row; every class weighs 1 without a price."""
    if price is None or price.currency_code is None:
        return dict.fromkeys(MODEL_TOKEN_CLASSES, Decimal(1))
    model_price = ModelPrice(currency=price.currency_code, **{name: getattr(price, name) for name in _PRICE_COLUMNS})
    return {name: model_price.rate(name) or Decimal(0) for name in MODEL_TOKEN_CLASSES}


async def _entry_groups(
    session: AsyncSession, viewer: User, project: Project, keys: Iterable[GroupKey]
) -> dict[GroupKey, list[_EntryGroup]]:
    """The visible counted entries of each price group, by price and currencies (one grouped query)."""
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    where = await reads.activity_where(session, viewer, project)
    group = (
        AiUsageEntry.user_id,
        AiUsageEntry.external_session_id,
        AiUsageEntry.usage_date,
        AiUsageEntry.model,
        AiUsageEntry.marginal_currency,
        AiUsageEntry.api_equivalent_currency,
        AiModelPrice.id,
    )
    rows = await session.execute(
        select(
            *group,
            AiModelPrice.currency_code,
            *(getattr(AiModelPrice, name) for name in _PRICE_COLUMNS),
            func.sum(AiUsageEntry.marginal_amount),
            func.sum(AiUsageEntry.api_equivalent_amount),
            *(func.sum(AiUsageEntry.class_total(name)) for name in MODEL_TOKEN_CLASSES),
        )
        .outerjoin(AiModelPrice, AiModelPrice.id == AiUsageEntry.price_id)
        .where(
            tuple_(
                AiUsageEntry.user_id, AiUsageEntry.external_session_id, AiUsageEntry.usage_date, AiUsageEntry.model
            ).in_(wanted),
            *where,
        )
        .group_by(*group)
    )
    out: dict[GroupKey, list[_EntryGroup]] = defaultdict(list)
    width = len(_PRICE_COLUMNS)
    for row in rows.all():
        user_id, external, day, model, marginal_currency, api_currency, price_id, currency = row[:8]
        rates = row[8 : 8 + width]
        marginal, api = row[8 + width], row[9 + width]
        tokens = dict(zip(MODEL_TOKEN_CLASSES, (int(v or 0) for v in row[10 + width :]), strict=True))
        price = None
        if price_id is not None:
            price = _Price(currency, *rates)
        out[(int(user_id), str(external), day, str(model))].append(
            _EntryGroup(
                tokens=tokens,
                marginal=Money(marginal, marginal_currency) if marginal is not None and marginal_currency else None,
                api_equivalent=Money(api, api_currency) if api is not None and api_currency else None,
                rates=_rates(price),
            )
        )
    return out


@dataclass(frozen=True)
class _Price:
    currency_code: str | None
    input: Decimal | None
    output: Decimal | None
    cache_write_5m: Decimal | None
    cache_write_1h: Decimal | None
    cache_read: Decimal | None
    reasoning: Decimal | None


def _caps(
    session_usage: Mapping[tuple[date, str], Mapping[str, Any]],
    groups: Mapping[GroupKey, list[_EntryGroup]],
    client: reads.ClientKey,
) -> dict[tuple[date, str], dict[str, Decimal]]:
    """Per day, model and class: the factor every thread's tokens are scaled by so that they fit the entries."""
    caps: dict[tuple[date, str], dict[str, Decimal]] = {}
    for (day, model), reported in session_usage.items():
        entries = groups.get((client[0], client[1], day, model), [])
        caps[(day, model)] = {}
        for name in MODEL_TOKEN_CLASSES:
            said = int(reported["tokens"].get(name) or 0)
            have = sum(e.tokens[name] for e in entries)
            caps[(day, model)][name] = Decimal(1) if said <= have else Decimal(have) / Decimal(said)
    return caps


def _add(found: dict[str, Decimal], money: Money | None, share: Decimal) -> None:
    if money is not None:
        found[money.currency] = found.get(money.currency, Decimal(0)) + money.amount * share


def _price_thread(
    work: reads.ThreadWork,
    client: reads.ClientKey,
    groups: Mapping[GroupKey, list[_EntryGroup]],
    caps: Mapping[tuple[date, str], Mapping[str, Decimal]],
) -> ThreadUsage:
    spend: dict[str, Decimal] = {}
    api: dict[str, Decimal] = {}
    tokens = 0
    models: set[str] = set()
    for (day, model), item in work.usage.items():
        entries = groups.get((client[0], client[1], day, model), [])
        cap = caps.get((day, model), {})
        have = {name: sum(e.tokens[name] for e in entries) for name in MODEL_TOKEN_CLASSES}
        shares: dict[str, Decimal] = {}
        for name in MODEL_TOKEN_CLASSES:
            held = Decimal(int(item["tokens"].get(name) or 0)) * cap.get(name, Decimal(1))
            if not have[name]:
                continue  # no entry the reader may see holds tokens of this class: none are shown
            held = min(held, Decimal(have[name]))
            tokens += int(held)
            shares[name] = held / Decimal(have[name])
        if not shares:
            continue
        models.add(model)
        for entry in entries:
            share = entry.weight(shares)
            _add(spend, entry.marginal, share)
            _add(api, entry.api_equivalent, share)
    if not models:
        return ThreadUsage()
    return ThreadUsage(
        tokens=tokens,
        spend=[Money(amount.quantize(AMOUNT_PLACES, rounding=ROUND_DOWN), c) for c, amount in sorted(spend.items())],
        api_equivalent=[
            Money(amount.quantize(AMOUNT_PLACES, rounding=ROUND_DOWN), c) for c, amount in sorted(api.items())
        ],
        models=sorted(models),
    )


async def thread_usage(
    session: AsyncSession,
    viewer: User,
    project: Project,
    threads: Iterable[reads.ThreadKey],
    by_thread: Mapping[reads.ThreadKey, reads.ThreadWork],
    by_session: Mapping[reads.ClientKey, reads.ThreadWork],
) -> dict[reads.ThreadKey, ThreadUsage]:
    """The breakdown of each of *threads* that reported usage by model (one query; none when no thread did).

    *by_thread* and *by_session* are :func:`reads.work_by_thread`'s answer:
    the session's rows of every thread cap the shares (see the module docstring).
    """
    wanted = [key for key in dict.fromkeys(threads) if (work := by_thread.get(key)) is not None and work.usage]
    if not wanted:
        return {}
    clients = {key[:2] for key in wanted}
    keys = [
        (client[0], client[1], day, model)
        for client in clients
        if (work := by_session.get(client)) is not None
        for day, model in work.usage
    ]
    groups = await _entry_groups(session, viewer, project, keys)
    caps = {client: _caps(by_session[client].usage, groups, client) for client in clients if client in by_session}
    out: dict[reads.ThreadKey, ThreadUsage] = {}
    for key in wanted:
        client = (key[0], key[1])
        priced = _price_thread(by_thread[key], client, groups, caps.get(client, {}))
        if priced.models:
            out[key] = priced
    return out


__all__ = ["ThreadUsage", "thread_usage"]
