"""The thread filter of an agent session's steps ("In Specivo"): which chips are shown, in batches.

A session with many subagents would list one chip per subagent. The row shows
:data:`THREAD_CHIPS` chips at first: All, Main and Unassigned, then the first
subagents. "Show more" loads :data:`THREAD_BATCH` more subagents (the
``threads`` query parameter counts the subagent chips shown). The chosen
subagent always has its chip, also when it lies past the shown ones.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from specivo.services.agent_session_steps import FILTER_ALL, FILTER_MAIN, FILTER_UNASSIGNED, thread_filter

#: Chips shown at first, the three fixed ones (All, Main, Unassigned) included.
THREAD_CHIPS = 20
#: Subagent chips each "Show more" adds.
THREAD_BATCH = 20
_FIXED_CHIPS = 3
#: Subagent chips shown at first.
FIRST_SUBAGENT_CHIPS = THREAD_CHIPS - _FIXED_CHIPS


def shown_subagents(text: str, total: int) -> int:
    """How many subagent chips the ``threads`` value *text* asks for, of *total*.

    At least :data:`FIRST_SUBAGENT_CHIPS`, then whole batches; never more than
    *total*. Anything that is not a number reads as the first batch.
    """
    try:
        asked = int(text)
    except ValueError:
        asked = 0
    if asked <= FIRST_SUBAGENT_CHIPS:
        return min(FIRST_SUBAGENT_CHIPS, total)
    batches = -(-(asked - FIRST_SUBAGENT_CHIPS) // THREAD_BATCH)
    return min(FIRST_SUBAGENT_CHIPS + batches * THREAD_BATCH, total)


@dataclass(frozen=True)
class ChipsQuery:
    """The request's chip parameters: ``threads`` as sent, and whether "Show more" asked for them."""

    threads: str = ""
    focus: bool = False


#: The first row of chips, as a request without ``threads`` asks for.
FIRST_ROW = ChipsQuery()


@dataclass(frozen=True)
class ThreadChips:
    """What the thread filter row renders."""

    #: The chips: All, Main, Unassigned, the shown subagents, and the chosen one when it lies past them.
    options: list[dict[str, Any]]
    #: The subagent chips shown (the ``threads`` value the row's links keep), 0 when all fit the first batch.
    shown: int
    #: Subagents without a chip yet.
    hidden: int
    #: Chips the next "Show more" adds.
    next_batch: int
    #: The query of the "Show more" link (the chosen filter kept), empty when every subagent has its chip.
    more_query: str = ""

    def query(self) -> dict[str, str]:
        """The ``threads`` parameter links keep, so a reload or another page shows the same chips."""
        return _kept(self.shown)


def _kept(shown: int) -> dict[str, str]:
    return {"threads": str(shown)} if shown > FIRST_SUBAGENT_CHIPS else {}


def thread_chips(
    names: dict[str | None, dict[str, Any]],
    chosen: str,
    chosen_value: str,
    partial_url: str,
    threads: str = "",
    *,
    focus: bool = False,
) -> ThreadChips:
    """The thread filter's chips for subagents *names* (thread: label), *chosen* the active filter.

    *chosen_value* is the filter as the URL carries it (``""`` for all).
    *threads* is the ``threads`` query value. With *focus* (the request came
    from "Show more") the first chip of the batch just loaded takes the focus.
    Each option's ``query`` is its link's query string.
    """
    subagents = [(thread, item) for thread, item in names.items() if thread is not None]
    shown = shown_subagents(threads, len(subagents))
    options: list[dict[str, Any]] = [
        {"value": "", "kind": "all", "selected": chosen == FILTER_ALL},
        {"value": FILTER_MAIN, "kind": "main", "selected": chosen == FILTER_MAIN},
        {"value": FILTER_UNASSIGNED, "kind": "unassigned", "selected": chosen == FILTER_UNASSIGNED},
    ]
    # The batch just loaded starts after the whole batches before it (the last one may be short).
    first_new = -1
    if focus and shown > FIRST_SUBAGENT_CHIPS:
        first_new = FIRST_SUBAGENT_CHIPS + (shown - FIRST_SUBAGENT_CHIPS - 1) // THREAD_BATCH * THREAD_BATCH
    for n, (thread, item) in enumerate(subagents):
        selected = chosen == thread_filter(thread)
        if n < shown or selected:
            options.append({"value": str(item["id"]), **item, "selected": selected, "autofocus": n == first_new})
    kept = _kept(shown)
    for option in options:
        option["partial_url"] = partial_url
        option["query"] = urlencode({**({"thread": option["value"]} if option["value"] else {}), **kept})
    hidden = len(subagents) - (len(options) - _FIXED_CHIPS)
    more_query = ""
    if hidden > 0:
        more = {**({"thread": chosen_value} if chosen_value else {}), "threads": str(shown + THREAD_BATCH)}
        more_query = urlencode({**more, "more": "1"})
    return ThreadChips(
        options=options,
        shown=shown,
        hidden=hidden,
        next_batch=min(THREAD_BATCH, hidden),
        more_query=more_query,
    )


def chip_row(
    names: dict[str | None, dict[str, Any]],
    chosen: str,
    chosen_value: str,
    partial_url: str,
    chips: ChipsQuery | None,
) -> tuple[ThreadChips | None, str]:
    """The thread filter row (``None`` without *chips*: no row) and the query the steps' pager keeps.

    The query holds the chosen filter (*chosen_value*, ``""`` for all) and the
    ``threads`` value of a row longer than the first.
    """
    row = thread_chips(names, chosen, chosen_value, partial_url, chips.threads, focus=chips.focus) if chips else None
    kept = {**({"thread": chosen_value} if chosen_value else {}), **(row.query() if row else {})}
    return row, urlencode(kept)


def thread_label(
    names: dict[str | None, dict[str, Any]], thread: str | None, assigned: bool, base: str
) -> dict[str, Any]:
    """How a step's thread is named: ``main``, a subagent (its name and page) or ``unassigned``."""
    if not assigned:
        return {"kind": "unassigned"}
    item = names.get(thread)
    if thread is None or item is None:
        return {"kind": "main"}
    return {**item, "url": f"{base}{item['id']}/"}


__all__ = [
    "FIRST_ROW",
    "FIRST_SUBAGENT_CHIPS",
    "ChipsQuery",
    "THREAD_BATCH",
    "THREAD_CHIPS",
    "ThreadChips",
    "chip_row",
    "shown_subagents",
    "thread_chips",
    "thread_label",
]
