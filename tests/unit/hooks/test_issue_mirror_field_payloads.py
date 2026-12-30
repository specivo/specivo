"""Labels, type, milestone, assignees and the Priority field of GitHub ``issues`` payloads, and what they leave out."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.hooks.providers import get_provider
from tests.fixtures.forge_hooks import issues_payload

pytestmark = pytest.mark.unit


def parsed(payload: dict[str, Any]) -> tuple[Any, ...]:
    event = get_provider("github").parse_issue(payload)
    assert event is not None
    return event.labels, event.type_name, event.milestone, event.assignees, event.priority


def bare(**issue: Any) -> dict[str, Any]:
    payload = issues_payload()
    for key in ("labels", "type", "milestone", "assignees", "issue_field_values"):
        payload["issue"].pop(key, None)
    payload["issue"].update(issue)
    return payload


def priority(name: Any) -> dict[str, Any]:
    return {
        "issue_field_id": 1,
        "issue_field_name": "Priority",
        "data_type": "single_select",
        "value": name,
        "single_select_option": {"id": 2, "name": name, "color": "red"},
    }


def test_a_payload_that_does_not_say_leaves_everything_unknown():
    assert parsed(bare()) == (None, None, None, None, None)


def test_a_payload_that_says_none_is_not_the_same():
    payload = bare(labels=[], type=None, milestone=None, assignees=[], issue_field_values=[])
    assert parsed(payload) == ((), "", "", (), "")


def test_the_values():
    payload = bare(
        labels=[{"name": "bug"}, {"name": "ux"}],
        type={"id": 1, "name": "Task"},
        milestone={"number": 3, "title": "1.0"},
        assignees=[{"login": "casey-example"}],
        issue_field_values=[{**priority("x"), "issue_field_name": "Effort"}, priority("P1")],
    )
    assert parsed(payload) == (("bug", "ux"), "Task", "1.0", ("casey-example",), "P1")


@pytest.mark.parametrize(
    "junk", [{}, "bug", 7, [None, 7, "bug", {"name": None}, {"login": 5}], {"name": ["x"]}, True], ids=repr
)
def test_other_shapes_are_no_values(junk):
    values = parsed(bare(labels=junk, type=junk, milestone=junk, assignees=junk, issue_field_values=junk))
    assert not any(values)


def test_names_and_their_number_are_cut():
    payload = bare(labels=[{"name": f"{index}-" + "x" * 5000} for index in range(500)])
    labels = parsed(payload)[0]
    assert len(labels) == 100 and max(map(len, labels)) == 256


@pytest.mark.parametrize(
    ("action", "field", "value"),
    [
        ("field_added", "Priority", "P0"),
        ("field_added", "priority", "P0"),
        ("field_removed", "Priority", ""),
        # About another field: nothing is known of the priority.
        ("field_added", "Effort", None),
    ],
)
def test_the_events_about_one_field(action, field, value):
    payload = bare()
    payload.update(
        action=action,
        issue_field={"id": 1, "name": field, "field_type": "single_select"},
        issue_field_value={"id": 5, "option": {"id": 2, "name": "P0"}},
    )
    assert parsed(payload)[-1] == value


@pytest.mark.parametrize(
    ("action", "key", "value", "name"),
    [
        ("labeled", "label", {"name": "bug"}, "bug"),
        ("unlabeled", "label", {"name": "bug"}, "bug"),
        ("untyped", "type", {"name": "Task"}, "Task"),
        ("demilestoned", "milestone", {"title": "1.0"}, "1.0"),
        ("unassigned", "assignee", {"login": "casey-example"}, "casey-example"),
        ("labeled", "label", None, None),
        ("labeled", "label", "bug", None),
        ("labeled", "assignee", {"login": "casey-example"}, None),
        ("edited", "label", {"name": "bug"}, None),
    ],
)
def test_the_one_name_an_event_is_about(action, key, value, name):
    payload = bare()
    for other in ("label", "type", "milestone", "assignee"):
        payload.pop(other, None)
    payload.update({"action": action, key: value})
    event = get_provider("github").parse_issue(payload)
    assert event is not None and event.changed_name == name
