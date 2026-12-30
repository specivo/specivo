"""Notification model rules without a database: kinds, categories, group keys, data, templates, cursors.

Covers:
- the kind-to-category mapping (a reply is direct) and the group key
- ``changes`` entries keep no free text, ``data`` merges keep the caps
- the API schema literals match the model constants
- every sentence template formats with its placeholders in every shipped
  locale, plural forms included
- names joined for the locale, the excerpt, the opaque cursor
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

import pytest

from specivo.core import notification_templates as tpl
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import activate, deactivate, recipient_locale
from specivo.models.notification import (
    CATEGORIES,
    KINDS,
    MAX_ACTORS,
    MAX_EVENTS,
    REASONS,
    category_for,
    change_entry,
    event_entry,
    group_key,
    merge_data,
)
from specivo.schemas import notification as schemas
from specivo.services.notification_render import EXCERPT_LENGTH, excerpt, join_names
from specivo.services.notification_store import ACTIONS, STATES, Cursor, NotificationFilter

pytestmark = pytest.mark.unit

_LOCALES = sorted(p.name for p in (Path(__file__).resolve().parents[2] / "specivo" / "locale").iterdir() if p.is_dir())


@pytest.fixture(autouse=True)
def _english():
    deactivate()
    yield
    deactivate()


# ---------------------------------------------------------------------------
# Kinds, categories, group keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "reason", "category"),
    [
        ("mention", "mentioned", "direct"),
        ("assignment", "assigned", "direct"),
        ("comment", "watching", "comments"),
        ("comment", "author", "comments"),
        ("comment", "reply", "direct"),
        ("status_change", "watching", "changes"),
        ("issue_change", "assigned", "changes"),
        ("conversation", "request_overdue", "direct"),
        ("conversation", "request_assigned", "direct"),
        ("system", "watching", "system"),
    ],
)
def test_kind_maps_to_its_preference_category(kind: str, reason: str, category: str) -> None:
    assert category_for(kind, reason) == category


def test_every_kind_has_a_category_and_unknown_kinds_are_refused() -> None:
    assert {category_for(k) for k in KINDS} == set(CATEGORIES)
    with pytest.raises(ValueError, match="unknown notification kind"):
        category_for("wiki_change")


def test_group_key_is_kind_and_issue() -> None:
    assert group_key("comment", 42) == "comment:issue:42"
    assert group_key("status_change", 7) != group_key("comment", 7)
    assert group_key("system", None) == "system:none"


def test_group_key_of_a_chat() -> None:
    assert group_key("conversation", None, conversation_id=9) == "conversation:conversation:9"
    for kind, issue_id, chat in (("conversation", None, None), ("system", None, 9), ("conversation", 1, 9)):
        with pytest.raises(ValueError, match="conversation|one subject"):
            group_key(kind, issue_id, conversation_id=chat)


def test_merged_rows_keep_the_requests_of_both() -> None:
    assert merge_data({"requests": [3, 1]}, {"requests": [2, 3]})["requests"] == [1, 2, 3]
    assert merge_data({"assigned": [3]}, {"assigned": [2], "requests": [1]}) | {"events": 0, "actor_ids": 0} == {
        "assigned": [2, 3],
        "requests": [1],
        "events": 0,
        "actor_ids": 0,
    }
    assert not {"requests", "assigned"} & merge_data({}, {}).keys()


def test_group_key_refuses_unknown_kinds_and_issueless_non_system_rows() -> None:
    with pytest.raises(ValueError, match="unknown notification kind"):
        group_key("reaction", 1)
    with pytest.raises(ValueError, match="only system"):
        group_key("comment", None)


def test_a_system_row_about_a_subject_has_a_group_of_its_own() -> None:
    assert group_key("system", None, subject=("recurring_pattern", 5)) == "system:recurring_pattern:5"
    assert group_key("system", None, subject=("recurring_pattern", 5)) != group_key("system", None)
    with pytest.raises(ValueError, match="only system"):
        group_key("comment", 1, subject=("recurring_pattern", 5))
    with pytest.raises(ValueError, match="unknown notification subject"):
        group_key("system", None, subject=("wiki_page", 5))


def test_group_key_fits_the_column() -> None:
    longest = max(KINDS, key=len)
    assert len(group_key(longest, 2**31 - 1)) <= 80


def test_schema_literals_match_the_model_constants() -> None:
    assert set(get_args(schemas.Kind)) == set(KINDS)
    assert set(get_args(schemas.Reason)) == set(REASONS)
    assert set(get_args(schemas.Category)) == set(CATEGORIES)
    assert set(get_args(schemas.State)) == set(STATES)
    assert set(get_args(schemas.Action)) == set(ACTIONS)


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------


def test_change_entries_keep_raw_ids_and_no_free_text() -> None:
    assert change_entry("status_id", 1, 3) == {"field": "status_id", "old": "1", "new": "3"}
    assert change_entry("assigned_to_id", None, 9) == {"field": "assigned_to_id", "old": None, "new": "9"}
    assert change_entry("subject", "Old title", "New title") == {"field": "subject", "old": None, "new": None}
    assert change_entry("description", "a", "b") == {"field": "description", "old": None, "new": None}


def test_merge_keeps_the_newest_events_in_time_order_and_distinct_actors_newest_first() -> None:
    start = datetime(2026, 11, 1, tzinfo=UTC)

    def doc(actor: int, minutes: list[int]) -> dict:
        return {
            "events": [event_entry(journal_id=m, actor_id=actor, at=start + timedelta(minutes=m)) for m in minutes],
            "actor_ids": [actor],
        }

    older = doc(1, list(range(8)))
    newer = doc(2, list(range(8, 14)))
    merged = merge_data(older, newer)
    assert len(merged["events"]) == MAX_EVENTS
    assert [e["journal_id"] for e in merged["events"]] == list(range(4, 14))
    assert merged["actor_ids"] == [2, 1]

    many = merge_data({"actor_ids": [5, 4, 3]}, {"actor_ids": [9, 8, 7, 4]})
    assert many["actor_ids"] == [9, 8, 7, 4, 5][:MAX_ACTORS]


# ---------------------------------------------------------------------------
# Templates in every locale
# ---------------------------------------------------------------------------


def test_the_locale_directories_are_found() -> None:
    assert {"en", "th"} <= set(_LOCALES)


@pytest.mark.parametrize("locale", _LOCALES)
def test_every_sentence_formats_in_every_shipped_locale(locale: str) -> None:
    activate(locale)
    for kind, single in tpl.SINGLE.items():
        assert str(single.format(actor="Maya Chen", status="In Progress")).strip(), kind
    for extra in (tpl.REPLY_SINGLE, tpl.STATUS_CHANGE_SINGLE_UNNAMED):
        assert extra.format(actor="Maya Chen").strip()
    for kind, grouped in {**tpl.GROUPED, "reply": tpl.REPLY_GROUPED}.items():
        for count in (1, 2, 5, 21, 101):
            assert grouped.format(count=count, actors="Maya Chen, Lee").strip(), (kind, count)
    for count in (1, 2, 5):
        assert tpl.OTHER_ACTORS.format(count=count).strip()
    for label in [*tpl.KIND_LABELS.values(), *tpl.REASON_LABELS.values(), *tpl.FIELD_LABELS.values()]:
        assert str(label).strip()
    for constant in (tpl.SOMEONE, tpl.INACCESSIBLE_TITLE, tpl.AGENT_LABEL, tpl.AUTOMATION_LABEL):
        assert str(constant).strip()


@pytest.mark.parametrize("locale", _LOCALES)
def test_the_mail_strings_still_format_in_every_locale(locale: str) -> None:
    ctx = {"issue_key": "ACME-1", "issue_subject": "Fix login", "actor_name": "Maya Chen"}
    with recipient_locale(locale):
        for lead in (
            tpl.ASSIGNMENT_EMAIL_LEAD,
            tpl.ISSUE_UPDATED_EMAIL_LEAD,
            tpl.COMMENT_EMAIL_LEAD,
            tpl.MENTION_EMAIL_LEAD,
            tpl.ASSIGNMENT_IN_APP_TITLE,
            tpl.ISSUE_UPDATED_IN_APP_TITLE,
            tpl.COMMENT_IN_APP_TITLE,
            tpl.MENTION_IN_APP_TITLE,
        ):
            assert lead.format(**ctx).strip()


def test_every_kind_has_a_sentence_and_a_label() -> None:
    assert set(tpl.SINGLE) == set(KINDS)
    assert set(tpl.GROUPED) == set(KINDS)
    assert set(tpl.KIND_LABELS) == set(KINDS)
    assert set(tpl.REASON_LABELS) == set(REASONS)


def test_plural_forms_pick_by_count_in_english() -> None:
    assert tpl.COMMENT_GROUPED.format(count=1, actors="Maya") == "1 comment by Maya"
    assert tpl.COMMENT_GROUPED.format(count=3, actors="Maya and Lee") == "3 comments by Maya and Lee"
    assert tpl.OTHER_ACTORS.format(count=1) == "1 other"
    assert tpl.OTHER_ACTORS.format(count=2) == "2 others"


def test_placeholders_are_whole_values_never_sentence_parts() -> None:
    # ``sender`` (an address), ``name`` (a mail source's name) and the mirror note's
    # ``provider``, ``reporter`` (a forge login) and ``url`` are whole values too.
    allowed = {
        "actor",
        "actors",
        "count",
        "status",
        "issue_key",
        "issue_subject",
        "actor_name",
        "sender",
        "name",
        "provider",
        "reporter",
        "url",
        "project",
        "chat",
    }
    import string

    texts = [str(getattr(tpl, n)._message) for n in dir(tpl) if isinstance(getattr(tpl, n), type(tpl.SOMEONE))]
    texts += [t for p in (*tpl.GROUPED.values(), tpl.REPLY_GROUPED, tpl.OTHER_ACTORS) for t in (p.singular, p.plural)]
    for text in texts:
        names = {f for _, f, _, _ in string.Formatter().parse(text) if f}
        assert names <= allowed, text


# ---------------------------------------------------------------------------
# Names, excerpt
# ---------------------------------------------------------------------------


def test_names_are_joined_for_the_locale_and_shortened() -> None:
    assert join_names(["Maya"]) == "Maya"
    assert join_names(["Maya", "Lee"]) == "Maya and Lee"
    assert join_names(["Maya", "Lee", "Kai"]) == "Maya, Lee, and Kai"
    assert join_names(["Maya", "Lee", "Kai", "Noor"]) == "Maya, Lee, and 2 others"
    assert join_names(["Maya"], hidden=2) == "Maya and 2 others"
    assert join_names([], hidden=1) == "Someone"


def test_names_are_joined_in_thai_without_errors() -> None:
    activate("th")
    joined = join_names(["Maya", "Lee", "Kai"])
    assert "Maya" in joined and "Kai" in joined


def test_excerpt_is_plain_text_and_cut_at_200_characters() -> None:
    assert excerpt(None) is None
    assert excerpt("   \n ") is None
    assert excerpt("**Bold**\n\n`code`  here") == "**Bold** `code` here"
    long = "word " * 100
    cut = excerpt(long)
    assert cut is not None and cut.endswith("…")
    assert len(cut) <= EXCERPT_LENGTH + 1


# ---------------------------------------------------------------------------
# Cursor and filter
# ---------------------------------------------------------------------------


def test_cursor_round_trips_and_is_opaque() -> None:
    cursor = Cursor(datetime(2026, 12, 1, 10, 15, 0, 123456, tzinfo=UTC), 4211)
    encoded = cursor.encode()
    assert "4211" not in encoded and "|" not in encoded
    assert Cursor.decode(encoded) == cursor


@pytest.mark.parametrize("value", ["", "not-a-cursor", "MjAyNi0xMi0wMVQxMDoxNTowMHw0MjEx", "!!!"])
def test_a_bad_cursor_is_a_validation_error(value: str) -> None:
    with pytest.raises(ValidationError):
        Cursor.decode(value)


def test_filter_refuses_unknown_states_and_kinds() -> None:
    with pytest.raises(ValidationError):
        NotificationFilter(state="archived")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        NotificationFilter(kinds=("reaction",))
