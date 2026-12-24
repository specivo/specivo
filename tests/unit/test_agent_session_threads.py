"""The thread filter chips of an agent session's steps: 20 at first, batches of 20, the chosen one kept."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

import pytest

from specivo.services.agent_session_steps import FILTER_ALL, FILTER_MAIN, thread_filter
from specivo.web.pages.agent_session_threads import ChipsQuery, shown_subagents, thread_chips

pytestmark = pytest.mark.unit

URL = "/projects/ACME/agent-sessions/7/timeline/"


def _names(count: int) -> dict[str | None, dict[str, Any]]:
    names: dict[str | None, dict[str, Any]] = {None: {"id": 7, "kind": "main"}}
    for n in range(count):
        names[f"t{n}"] = {"id": 100 + n, "kind": "subagent", "agent_type": "code-reviewer", "thread": f"t{n}"}
    return names


def _subagent_ids(chips: Any) -> list[str]:
    return [o["value"] for o in chips.options[3:]]


@pytest.mark.parametrize(
    ("text", "total", "expected"),
    [
        ("", 100, 17),
        ("abc", 100, 17),
        ("-5", 100, 17),
        ("17", 100, 17),
        ("18", 100, 37),
        ("37", 100, 37),
        ("57", 100, 57),
        ("999999", 100, 100),
        ("", 4, 4),
        ("37", 30, 30),
    ],
)
def test_shown_subagents_rounds_to_whole_batches(text: str, total: int, expected: int) -> None:
    assert shown_subagents(text, total) == expected


def test_first_row_is_twenty_chips_with_the_fixed_ones_first() -> None:
    chips = thread_chips(_names(100), FILTER_ALL, "", URL)
    assert len(chips.options) == 20
    assert [o["kind"] for o in chips.options[:3]] == ["all", "main", "unassigned"]
    assert _subagent_ids(chips) == [str(100 + n) for n in range(17)]
    assert chips.options[0]["selected"]
    assert (chips.hidden, chips.next_batch) == (83, 20)
    assert parse_qs(chips.more_query) == {"threads": ["37"], "more": ["1"]}
    # The first row keeps nothing in the links.
    assert chips.query() == {}
    assert chips.options[3]["query"] == "thread=100"
    assert chips.options[0]["query"] == ""


def test_show_more_adds_a_batch_and_focuses_its_first_chip() -> None:
    chips = thread_chips(_names(100), FILTER_MAIN, "main", URL, ChipsQuery("37", focus=True))
    assert len(chips.options) == 40
    assert [o["value"] for o in chips.options if o.get("autofocus")] == ["117"]
    assert chips.query() == {"threads": "37"}
    assert parse_qs(chips.options[5]["query"]) == {"thread": ["102"], "threads": ["37"]}
    assert parse_qs(chips.more_query) == {"thread": ["main"], "threads": ["57"], "more": ["1"]}
    # Without "Show more" (a reload, another page) nothing takes the focus.
    plain = thread_chips(_names(100), FILTER_MAIN, "main", URL, ChipsQuery("37"))
    assert not any(o.get("autofocus") for o in plain.options)


def test_a_short_last_batch_focuses_its_first_chip_and_ends_the_row() -> None:
    chips = thread_chips(_names(30), FILTER_ALL, "", URL, ChipsQuery("37", focus=True))
    assert len(chips.options) == 33
    assert [o["value"] for o in chips.options if o.get("autofocus")] == ["117"]
    assert (chips.hidden, chips.more_query) == (0, "")


def test_a_chosen_subagent_past_the_row_keeps_its_chip() -> None:
    chips = thread_chips(_names(100), thread_filter("t90"), "190", URL)
    assert len(chips.options) == 21
    chosen = chips.options[-1]
    assert (chosen["value"], chosen["selected"]) == ("190", True)
    assert chips.hidden == 82
    assert parse_qs(chips.more_query) == {"thread": ["190"], "threads": ["37"], "more": ["1"]}


def test_a_chosen_subagent_in_the_row_is_marked() -> None:
    chips = thread_chips(_names(5), thread_filter("t2"), "102", URL)
    assert [o["value"] for o in chips.options if o["selected"]] == ["102"]
    assert chips.more_query == "" and chips.hidden == 0


def test_show_more_keeps_the_steps_page() -> None:
    chips = thread_chips(_names(100), FILTER_ALL, "", URL, paging=[("page", "3"), ("per_page", "50")])
    assert parse_qs(chips.more_query) == {"threads": ["37"], "page": ["3"], "per_page": ["50"], "more": ["1"]}
    # A chip is a new filter: it starts at page one.
    assert "page" not in chips.options[4]["query"]
    assert chips.partial_url == URL


def test_a_chosen_subagent_in_the_next_batch_is_not_counted_or_focused_again() -> None:
    first = thread_chips(_names(100), thread_filter("t20"), "120", URL)
    assert len(first.options) == 21 and first.next_batch == 19
    more = thread_chips(_names(100), thread_filter("t20"), "120", URL, ChipsQuery("37", focus=True))
    assert len(more.options) == 40
    assert [o["value"] for o in more.options if o.get("autofocus")] == ["117"]
    chosen_first = thread_chips(_names(100), thread_filter("t17"), "117", URL, ChipsQuery("37", focus=True))
    assert [o["value"] for o in chosen_first.options if o.get("autofocus")] == ["118"]


def test_chips_query_defaults() -> None:
    assert ChipsQuery() == ChipsQuery("", focus=False)
