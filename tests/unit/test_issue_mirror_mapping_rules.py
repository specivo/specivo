"""The rules of field mapping as tables: who decides a field, who owns it, and what a forge value can do."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.schemas.repository import IssueMirrorFilters, IssueMirrorSettings
from specivo.services.issue_mirror import applied, mapping
from specivo.services.issue_mirror.mapping import Picture, name_key

pytestmark = pytest.mark.unit


def keys(*names: str) -> frozenset[str]:
    return frozenset(name_key(name) for name in names)


def rules(*rows: tuple[str, str, str, int], **more: Any) -> IssueMirrorSettings:
    names = ("source", "value", "target", "target_id")
    return IssueMirrorSettings.model_validate(
        {"tracker_id": 1, "rules": [dict(zip(names, row, strict=True)) for row in rows], **more}
    )


BUG, LATER_BUG = ("label", "bug", "tracker", 11), ("label", "bug", "tracker", 12)
FEATURE = ("label", "feature", "tracker", 13)
TYPE_TASK = ("type", "Task", "tracker", 14)
URGENT, P1 = ("label", "urgent", "priority", 21), ("priority", "P1", "priority", 22)
TAG_UI, TAG_UI_TOO, TAG_API = ("label", "ui", "tag", 31), ("label", "frontend", "tag", 31), ("label", "api", "tag", 32)
DONE, AGAIN = ("state", "completed", "status", 41), ("state", "reopened", "status", 42)
CASEY, ROBIN = ("assignee", "casey-example", "assignee", 51), ("assignee", "robin-example", "assignee", 52)


@pytest.mark.parametrize(
    ("block", "picture", "fields", "tags"),
    [
        # Nothing is decided without rules, whatever the issue has.
        (rules(), Picture(labels=keys("bug"), type=keys("Task")), {}, {}),
        # A label, in any case; else the default; not known is no match either.
        (rules(BUG), Picture(labels=keys("BUG")), {"tracker": 0}, {}),
        (rules(BUG), Picture(labels=keys("bugs")), {"tracker": None}, {}),
        (rules(BUG), Picture(), {"tracker": None}, {}),
        # The first matching rule wins, by the order of the rules and not of the labels.
        (rules(BUG, LATER_BUG), Picture(labels=keys("bug")), {"tracker": 0}, {}),
        (rules(FEATURE, BUG), Picture(labels=keys("bug", "feature")), {"tracker": 0}, {}),
        (rules(FEATURE, BUG), Picture(labels=keys("bug")), {"tracker": 1}, {}),
        # A type wins over a label for the tracker, wherever it stands; a label wins over no type.
        (rules(BUG, TYPE_TASK), Picture(labels=keys("bug"), type=keys("task")), {"tracker": 1}, {}),
        (rules(BUG, TYPE_TASK), Picture(labels=keys("bug"), type=frozenset()), {"tracker": 0}, {}),
        # The Priority field over a label.
        (rules(URGENT, P1), Picture(labels=keys("urgent"), priority=keys("p1")), {"priority": 1}, {}),
        (rules(URGENT, P1), Picture(labels=keys("urgent"), priority=keys("p2")), {"priority": 0}, {}),
        # Every matching tag, each once, by its first rule.
        (rules(TAG_UI, TAG_UI_TOO, TAG_API), Picture(labels=keys("ui", "frontend")), {}, {31: 0}),
        (rules(TAG_UI, TAG_API), Picture(labels=keys("api", "ui")), {}, {31: 0, 32: 1}),
        # One label can decide several fields.
        (
            rules(BUG, ("label", "bug", "priority", 21), ("label", "bug", "tag", 31)),
            Picture(labels=keys("bug")),
            {"tracker": 0, "priority": 1},
            {31: 2},
        ),
        # The first assignee rule that matches, not GitHub's first assignee.
        (rules(CASEY, ROBIN), Picture(assignees=keys("robin-example", "casey-example")), {"assignee": 0}, {}),
        (rules(CASEY, ROBIN), Picture(assignees=keys("robin-example")), {"assignee": 1}, {}),
        # States.
        (rules(DONE, AGAIN), Picture(state=keys("completed")), {"status": 0}, {}),
        (rules(DONE, AGAIN), Picture(state=keys("reopened")), {"status": 1}, {}),
        (rules(DONE), Picture(state=keys("duplicate")), {"status": None}, {}),
        # A value only counts for its own kind of rule: a label "Task" is no type.
        (rules(TYPE_TASK), Picture(labels=keys("task"), type=frozenset()), {"tracker": None}, {}),
        (rules(CASEY), Picture(labels=keys("casey-example"), assignees=frozenset()), {"assignee": None}, {}),
    ],
)
def test_which_rule_decides(block, picture, fields, tags):
    decided = mapping.decide(block, picture)
    assert (decided.fields, decided.tags) == (fields, tags)


@pytest.mark.parametrize(
    ("filters", "labels", "is_bot", "why"),
    [
        ({}, None, False, None),
        ({}, None, True, None),
        ({"skip_bots": True}, keys("bug"), True, "bot"),
        ({"skip_bots": True}, None, False, None),
        ({"with_labels": ["Bug", "ux"]}, keys("bug"), False, None),
        ({"with_labels": ["bug"]}, keys("other"), False, "label_missing"),
        ({"with_labels": ["bug"]}, frozenset(), False, "label_missing"),
        ({"without_labels": ["spam"]}, keys("SPAM"), False, "label_excluded"),
        ({"without_labels": ["spam"]}, frozenset(), False, None),
        # The exclusion wins, and what is not known lets nothing in.
        ({"with_labels": ["bug"], "without_labels": ["spam"]}, keys("bug", "spam"), False, "label_excluded"),
        ({"with_labels": ["bug"], "without_labels": ["bug"]}, keys("bug"), False, "label_excluded"),
        ({"with_labels": ["bug"]}, None, False, "labels_unknown"),
        ({"without_labels": ["spam"]}, None, False, "labels_unknown"),
    ],
)
def test_which_issues_come_in(filters, labels, is_bot, why):
    assert mapping.filtered(IssueMirrorFilters.model_validate(filters), labels, is_bot=is_bot) == why


SEEN = Picture(labels=keys("bug"), type=frozenset())


@pytest.mark.parametrize(
    ("now", "named", "only_named", "news"),
    [
        # The same again is no news, also when the event is about it.
        (Picture(labels=keys("bug")), "labels", False, set()),
        # A part that changed, whatever the event is about: an earlier event may have been lost.
        (Picture(labels=keys("ux")), None, False, {"labels"}),
        (Picture(labels=frozenset(), type=keys("Task")), "type", False, {"labels", "type"}),
        # What the payload does not say is no news: a missing field clears nothing.
        (Picture(), "labels", False, set()),
        # Never seen before: only remembered, unless the event is about it.
        (Picture(milestone=keys("1.0")), None, False, set()),
        (Picture(milestone=keys("1.0")), "milestone", False, {"milestone"}),
        # Of the same second only what the event is about.
        (Picture(labels=keys("ux"), type=keys("Task")), "type", True, {"type"}),
        (Picture(labels=keys("ux")), None, True, set()),
    ],
)
def test_what_is_news(now, named, only_named, news):
    assert set(mapping.changed_sources(SEEN, now, named={named} - {None}, only_named=only_named)) == news


@pytest.mark.parametrize(
    ("part", "before", "name", "removed", "after"),
    [
        ("labels", keys("a"), "B", False, keys("a", "b")),
        ("labels", keys("a", "b"), "A", True, keys("b")),
        ("labels", keys("b"), "a", True, keys("b")),
        ("assignees", frozenset(), "casey-example", False, keys("casey-example")),
        # An issue has one type and one milestone: the old one taken off after the new one was set changes nothing.
        ("type", keys("Task"), "Bug", False, keys("Bug")),
        ("milestone", keys("2.0"), "1.0", True, keys("2.0")),
        ("milestone", keys("1.0"), "1.0", True, frozenset()),
    ],
)
def test_what_one_change_leaves(part, before, name, removed, after):
    assert mapping.one_change(part, before, name, removed=removed) == after


@pytest.mark.parametrize(
    ("held_back", "is_private", "created_private", "out"),
    [
        (False, False, False, set()),
        (False, False, True, set()),
        (False, True, True, set()),
        # Made private by the team: whoever is assigned would see it.
        (False, True, False, {"assignee"}),
        (True, False, False, {"assignee", "tracker"}),
    ],
)
def test_what_the_forge_may_not_change(held_back, is_private, created_private, out):
    names = {"assignee", "tracker", "status"}
    kept = applied.kept_out(names, held_back=held_back, is_private=is_private, created_private=created_private)
    assert kept == out


@pytest.mark.parametrize(
    ("holds", "taken", "latest", "incoming", "mirrors"),
    [
        ("a", "a", "a", "b", True),
        ("team", "a", "a", "b", False),
        # Someone gave it the forge's value, the one before or the new one: it follows again.
        ("a", "old", "a", "b", True),
        ("b", "old", "a", "b", True),
        # Never set by a rule before.
        ("default", "default", None, "b", True),
        ("team", "default", None, "b", False),
        # Not known who set it.
        ("x", None, None, "b", False),
    ],
)
def test_who_owns_a_field(holds, taken, latest, incoming, mirrors):
    assert applied.may_replace(holds=holds, taken=taken, latest=latest, incoming=incoming) is mirrors


@pytest.mark.parametrize(
    ("wanted", "given", "present", "add", "remove", "after"),
    [
        ({1}, set(), set(), {1}, set(), {1}),
        ({1}, {1}, {1}, set(), set(), {1}),
        (set(), {1}, {1, 2}, set(), {1}, set()),
        # The team's own tag is neither claimed nor removed.
        ({1}, set(), {1}, set(), set(), set()),
        (set(), set(), {1}, set(), set(), set()),
        # The team took it off: it stays off while the rules want it, and nothing is left to remove later.
        ({1}, {1}, set(), set(), set(), {1}),
        (set(), {1}, set(), set(), set(), set()),
    ],
)
def test_who_owns_a_tag(wanted, given, present, add, remove, after):
    changes = applied.tag_changes(wanted=wanted, given=given, present=present)
    assert (changes.add, changes.remove, changes.given) == (add, remove, after)


@pytest.mark.parametrize(
    ("state", "reason", "reopened", "value"),
    [
        ("closed", "completed", False, "completed"),
        ("closed", "not_planned", False, "not_planned"),
        ("closed", None, False, ""),
        # A reason nobody knows, or one that is a rule's word for something else.
        ("closed", "whatever", False, ""),
        ("closed", "reopened", False, ""),
        ("open", "reopened", True, "reopened"),
        ("open", "reopened", False, ""),
        (None, None, False, None),
        ("odd", None, False, None),
    ],
)
def test_the_state_as_rules_name_it(state, reason, reopened, value):
    assert mapping.state_value(state, reason, reopened=reopened) == value


def test_a_picture_survives_being_stored():
    picture = Picture(labels=keys("bug", "ux"), type=frozenset(), state=keys("completed"))
    assert Picture.load(picture.stored()) == picture
    assert "bug" not in str(picture.stored())
    assert Picture.load(None) == Picture.load({"labels": "bug", "odd": [1]}) == Picture()


def test_names_are_compared_without_case_and_unicode_form():
    assert name_key(" Stra\u00dfe ") == name_key("STRASSE")
    assert name_key("Caf\u00e9") == name_key("cafe\u0301")
    assert name_key("bug") != name_key("bu\u200bg")
