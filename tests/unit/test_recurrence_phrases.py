"""Meeting series rules in words: whole-phrase strings, so ordinals agree with weekdays in every locale.

No database. Each shipped locale renders a few rules through ``rule_text``, so
the phrases are checked in the sentence they sit in (Russian "в третью среду"
after "Раз в 1 месяц", not "первый среда"), and every weekday / position
combination is checked to have its own translated msgid in every catalog.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from babel.messages.pofile import read_po

from specivo.core.i18n import activate, deactivate
from specivo.schemas.meeting_series import SeriesRecurrence
from specivo.web import meeting_series_view, recurrence_phrases
from specivo.web.meeting_series_view import WEEKDAYS, rule_text

pytestmark = pytest.mark.unit

LOCALE_DIR = Path(recurrence_phrases.__file__).resolve().parent.parent / "locale"
#: The shipped locales with translations (``en`` is the source language).
TRANSLATED = ("es", "fr", "ru", "th", "zh")


@pytest.fixture
def locale() -> Iterator[Any]:
    yield activate
    deactivate()


def _text(**parts: Any) -> str:
    # 03:00 UTC is 10:00 in Bangkok.
    out = SimpleNamespace(
        recurrence=SeriesRecurrence(**parts),
        dtstart=datetime(2026, 12, 7, 3, 0, tzinfo=UTC),
        timezone="Asia/Bangkok",
    )
    return rule_text(out)  # type: ignore[arg-type]


THIRD_WEDNESDAY = {"freq": "monthly", "byday": ["3WE"]}
SECOND_TUESDAY_LAST_FRIDAY = {"freq": "monthly", "byday": ["2TU", "-1FR"], "count": 6}
FIRST_AND_LAST_SUNDAY = {"freq": "monthly", "byday": ["SU"], "bysetpos": [1, -1]}
LAST_WORKDAY = {"freq": "monthly", "byday": ["MO", "TU", "WE", "TH", "FR"], "bysetpos": [-1]}
TUESDAY_WEDNESDAY = {"freq": "weekly", "interval": 2, "byday": ["TU", "WE"]}


@pytest.mark.parametrize(
    ("lang", "parts", "expected"),
    [
        ("en", THIRD_WEDNESDAY, "Every month on the third Wednesday at 10:00 (Asia/Bangkok)"),
        ("en", SECOND_TUESDAY_LAST_FRIDAY, "Every month on the second Tuesday and the last Friday at 10:00"),
        ("en", FIRST_AND_LAST_SUNDAY, "Every month on the first Sunday and the last Sunday at 10:00"),
        ("en", LAST_WORKDAY, "Every month on the last of Monday, Tuesday, Wednesday, Thursday and Friday at"),
        ("en", TUESDAY_WEDNESDAY, "Every 2 weeks on Tuesday and Wednesday at 10:00"),
        ("ru", THIRD_WEDNESDAY, "Раз в 1 месяц в третью среду в 10:00 (Asia/Bangkok)"),
        ("ru", SECOND_TUESDAY_LAST_FRIDAY, "Раз в 1 месяц во второй вторник и в последнюю пятницу в 10:00"),
        ("ru", FIRST_AND_LAST_SUNDAY, "Раз в 1 месяц в первое воскресенье и в последнее воскресенье в 10:00"),
        ("ru", LAST_WORKDAY, "в последний из дней: понедельник, вторник, среда, четверг и пятница в 10:00"),
        ("ru", TUESDAY_WEDNESDAY, "Раз в 2 недели во вторник и в среду в 10:00"),
        ("fr", THIRD_WEDNESDAY, "Tous les mois le troisième mercredi à 10:00"),
        ("fr", SECOND_TUESDAY_LAST_FRIDAY, "le deuxième mardi et le dernier vendredi à 10:00"),
        ("fr", TUESDAY_WEDNESDAY, "Toutes les 2 semaines le mardi et le mercredi à 10:00"),
        ("es", THIRD_WEDNESDAY, "Cada mes el tercer miércoles a las 10:00"),
        ("es", SECOND_TUESDAY_LAST_FRIDAY, "el segundo martes y el último viernes a las 10:00"),
        ("es", TUESDAY_WEDNESDAY, "Cada 2 semanas el martes y el miércoles a las 10:00"),
        ("th", THIRD_WEDNESDAY, "ในวันพุธที่สาม เวลา 10:00"),
        ("th", FIRST_AND_LAST_SUNDAY, "ในวันอาทิตย์แรก และ วันอาทิตย์สุดท้าย"),
        ("zh", THIRD_WEDNESDAY, "在第三个星期三 于 10:00"),
        ("zh", SECOND_TUESDAY_LAST_FRIDAY, "在第二个星期二和最后一个星期五"),
        ("zh", LAST_WORKDAY, "在星期一, 星期二, 星期三, 星期四和星期五中的最后一天"),
    ],
)
def test_rule_reads_as_one_phrase(locale: Any, lang: str, parts: dict[str, Any], expected: str) -> None:
    locale(lang)
    assert expected in _text(**parts)


def test_russian_ordinal_agrees_with_the_weekday(locale: Any) -> None:
    locale("ru")
    text = _text(freq="monthly", byday=["1WE"])
    assert "в первую среду" in text
    assert "первый" not in text


def test_position_without_its_own_phrase_is_said_by_number(locale: Any) -> None:
    locale("en")
    assert "on occurrence 2 from the end of Monday and Friday at" in _text(
        freq="monthly", byday=["MO", "FR"], bysetpos=[-2]
    )
    assert "on the Saturday number 10 at" in _text(freq="yearly", byday=["10SA"])
    assert "on the Monday number 2 from the end at" in _text(freq="monthly", byday=["-2MO"])
    assert "on the Monday number 2 from the end at" in _text(freq="monthly", byday=["MO"], bysetpos=[-2])
    locale("ru")
    assert "в 2-й с конца из дней: понедельник и пятница" in _text(freq="monthly", byday=["MO", "FR"], bysetpos=[-2])
    assert "в день недели «понедельник» № 2 с конца" in _text(freq="monthly", byday=["-2MO"])
    locale("zh")
    assert "在第 10 个星期六" in _text(freq="yearly", byday=["10SA"])


def test_tokens_the_view_cannot_read_are_shown_as_given() -> None:
    assert meeting_series_view._weekday_token("2XX") == "2XX"
    assert meeting_series_view._weekday_token("XMO") == "XMO"
    assert meeting_series_view._nth_weekdays(["XX"], [1]) == "on the first of XX"


def test_tables_cover_every_weekday_and_position() -> None:
    assert set(recurrence_phrases.weekday_phrases()) == set(WEEKDAYS)
    expected = {(p, d) for p in recurrence_phrases.POSITIONS for d in WEEKDAYS}
    assert set(recurrence_phrases.nth_weekday_phrases()) == expected
    assert set(recurrence_phrases.set_position_phrases()) == set(recurrence_phrases.POSITIONS)


def _phrases() -> list[str]:
    """Every phrase in English, from the tables (the active locale is ``en``)."""
    return [
        *recurrence_phrases.weekday_phrases().values(),
        *recurrence_phrases.nth_weekday_phrases().values(),
        *recurrence_phrases.set_position_phrases().values(),
        recurrence_phrases.days_frame("%(days)s"),
        recurrence_phrases.set_position_phrase(7, "%(days)s"),
        recurrence_phrases.set_position_phrase(-7, "%(days)s"),
        recurrence_phrases.nth_weekday_fallback(7, "%(day)s"),
        recurrence_phrases.nth_weekday_fallback(-7, "%(day)s"),
    ]


@pytest.mark.parametrize("lang", TRANSLATED)
def test_every_phrase_is_translated(locale: Any, lang: str) -> None:
    english = _phrases()
    assert len(english) == len(set(english)) == 7 + 42 + 6 + 1 + 4
    locale(lang)
    translated = _phrases()
    untranslated = [e for e, t in zip(english, translated, strict=True) if e == t]
    assert untranslated == []


@pytest.mark.parametrize("lang", ("en", *TRANSLATED))
def test_every_phrase_has_a_msgid_with_context(lang: str) -> None:
    with (LOCALE_DIR / lang / "LC_MESSAGES" / "specivo.po").open("rb") as handle:
        catalog = read_po(handle)
    keys = {(m.context, m.id) for m in catalog if m.id and m.context and m.context.startswith("recurrence ")}
    nth = {
        ("recurrence monthly weekday", f"the {p} {d}")
        for p in ("first", "second", "third", "fourth", "fifth", "last")
        for d in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    }
    assert nth <= keys
    assert len(keys) == 7 + 42 + 6 + 1 + 4
    fuzzy = [m.id for m in catalog if m.context and m.context.startswith("recurrence ") and m.fuzzy]
    assert fuzzy == []


def test_unknown_locale_falls_back_to_english(locale: Any) -> None:
    locale("zz")
    assert recurrence_phrases.nth_weekday_phrase(2, "TU") == "the second Tuesday"
    assert recurrence_phrases.nth_weekday_phrase(6, "TU") is None
