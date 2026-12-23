"""The timeline page's URL state (:mod:`specivo.web.timeline_view`): parsing, canonical URLs, the endpoint URL."""

from __future__ import annotations

import pytest

from specivo.services.timeline_service import Dependency, parse_id
from specivo.web.timeline_view import TimelineState, followed_predecessors, parse_state, violated_predecessors

pytestmark = pytest.mark.unit

PATH = "/projects/ACME/timeline/"


def test_defaults_are_left_out_of_both_urls() -> None:
    state = parse_state({})

    assert state == TimelineState()
    assert state.url(PATH) == PATH
    assert state.api_url("ACME") == "/api/v1/projects/ACME/timeline/"
    assert not state.filtered


def test_every_value_is_carried_and_the_zoom_stays_on_the_page() -> None:
    state = parse_state(
        {
            "group": "Assignee",
            "zoom": "month",
            "version": "12",
            "sprint": "none",
            "assignee": "me",
            "status": "open",
            "since": "2026-12-01",
            "until": "2026-12-31",
        }
    )

    assert state.url(PATH) == (
        f"{PATH}?group=assignee&zoom=month&version=12&sprint=none&assignee=me&status=open"
        "&since=2026-12-01&until=2026-12-31"
    )
    # The endpoint gets the grouping and the filters, never the zoom (the chart's own business).
    assert state.api_url("ACME") == (
        "/api/v1/projects/ACME/timeline/?group=assignee&version=12&sprint=none&assignee=me&status=open"
        "&since=2026-12-01&until=2026-12-31"
    )
    assert state.filtered


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"group": "colour"}, TimelineState()),
        ({"zoom": "year"}, TimelineState()),
        ({"version": "1.9"}, TimelineState()),
        ({"version": "٣"}, TimelineState()),  # a non-ASCII digit is no id
        ({"sprint": "9" * 21}, TimelineState()),
        ({"version": "2147483648"}, TimelineState()),  # beyond int4: no id either
        ({"sprint": "+5"}, TimelineState()),
        ({"version": "007"}, TimelineState(version="7")),  # an id in its canonical form
        ({"status": "all"}, TimelineState()),
        ({"status": "Resolved"}, TimelineState()),
        ({"since": "x" * 41}, TimelineState()),
        ({"assignee": "a" * 201}, TimelineState()),
        ({"version": " NONE "}, TimelineState(version="none")),
    ],
)
def test_values_out_of_range_fall_back_to_their_defaults(params: dict[str, str], expected: TimelineState) -> None:
    assert parse_state(params) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12", 12),
        ("0", 0),
        ("2147483647", 2147483647),
        ("2147483648", None),
        ("99999999999", None),
        ("", None),
        ("-1", None),
        (" 1", None),
        ("1.0", None),
        ("\u00b2", None),  # "²".isdigit() is true, int() refuses it
        ("\u0663", None),  # an Arabic-Indic digit
    ],
)
def test_parse_id_takes_ascii_int4_ids_only(text: str, expected: int | None) -> None:
    assert parse_id(text) == expected


def test_changes_override_the_state_in_links() -> None:
    state = parse_state({"group": "parent", "zoom": "day", "status": "closed"})

    assert state.url(PATH, group="version") == f"{PATH}?zoom=day&status=closed"
    assert state.url(PATH, status="") == f"{PATH}?group=parent&zoom=day"


def test_violated_predecessors_by_successor_in_order() -> None:
    deps = [
        Dependency("ACME-1", "ACME-3", 0, True),
        Dependency("ACME-2", "ACME-3", None, True),
        Dependency("ACME-4", "ACME-5", 2, False),
    ]

    assert violated_predecessors(deps) == {"ACME-3": ["ACME-1", "ACME-2"]}


def test_followed_predecessors_keep_the_unbroken_links_with_their_delay() -> None:
    kept = Dependency("ACME-4", "ACME-5", 2, False)
    deps = [Dependency("ACME-1", "ACME-3", 0, True), kept, Dependency("ACME-6", "ACME-5", None, False)]

    follows = followed_predecessors(deps)

    assert list(follows) == ["ACME-5"]
    assert [(d.predecessor, d.delay) for d in follows["ACME-5"]] == [("ACME-4", 2), ("ACME-6", None)]
