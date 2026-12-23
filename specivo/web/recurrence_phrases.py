"""Recurrence phrases as whole translatable strings, so each language can make them agree.

A rule such as "every month on the second Wednesday" cannot be built from a
translated ordinal and a weekday name: in Russian the ordinal takes the
weekday's gender and the case the sentence needs ("во вторую среду"), in
French and Spanish the article and the ordinal's form change too. So every
weekday, every "nth weekday" (first to fifth, and last) and every "nth of
these days" is its own msgid with a ``msgctxt``, and the lookup tables below
list each one literally, for the extractor to find.

How they fit together: the frame ``on %(days)s`` (context ``recurrence days``)
holds a list of :func:`weekday_phrase` / :func:`nth_weekday_phrase` items, or
of :func:`set_position_phrase` items. A language whose preposition depends on
the word after it (Russian "в" / "во") puts the preposition into each phrase
and translates the frame as just ``%(days)s``.
"""

from __future__ import annotations

from specivo.core.i18n import pgettext

#: Positions that have their own phrases: first to fifth, and last.
POSITIONS = (1, 2, 3, 4, 5, -1)


def weekday_phrases() -> dict[str, str]:
    """A weekday in the frame ``on %(days)s``, by its rule code, in the active locale."""
    return {
        "MO": pgettext("recurrence weekday", "Monday"),
        "TU": pgettext("recurrence weekday", "Tuesday"),
        "WE": pgettext("recurrence weekday", "Wednesday"),
        "TH": pgettext("recurrence weekday", "Thursday"),
        "FR": pgettext("recurrence weekday", "Friday"),
        "SA": pgettext("recurrence weekday", "Saturday"),
        "SU": pgettext("recurrence weekday", "Sunday"),
    }


def nth_weekday_phrases() -> dict[tuple[int, str], str]:
    """The nth weekday of a month ("the second Tuesday"), by position and code, in the active locale."""
    return {
        (1, "MO"): pgettext("recurrence monthly weekday", "the first Monday"),
        (2, "MO"): pgettext("recurrence monthly weekday", "the second Monday"),
        (3, "MO"): pgettext("recurrence monthly weekday", "the third Monday"),
        (4, "MO"): pgettext("recurrence monthly weekday", "the fourth Monday"),
        (5, "MO"): pgettext("recurrence monthly weekday", "the fifth Monday"),
        (-1, "MO"): pgettext("recurrence monthly weekday", "the last Monday"),
        (1, "TU"): pgettext("recurrence monthly weekday", "the first Tuesday"),
        (2, "TU"): pgettext("recurrence monthly weekday", "the second Tuesday"),
        (3, "TU"): pgettext("recurrence monthly weekday", "the third Tuesday"),
        (4, "TU"): pgettext("recurrence monthly weekday", "the fourth Tuesday"),
        (5, "TU"): pgettext("recurrence monthly weekday", "the fifth Tuesday"),
        (-1, "TU"): pgettext("recurrence monthly weekday", "the last Tuesday"),
        (1, "WE"): pgettext("recurrence monthly weekday", "the first Wednesday"),
        (2, "WE"): pgettext("recurrence monthly weekday", "the second Wednesday"),
        (3, "WE"): pgettext("recurrence monthly weekday", "the third Wednesday"),
        (4, "WE"): pgettext("recurrence monthly weekday", "the fourth Wednesday"),
        (5, "WE"): pgettext("recurrence monthly weekday", "the fifth Wednesday"),
        (-1, "WE"): pgettext("recurrence monthly weekday", "the last Wednesday"),
        (1, "TH"): pgettext("recurrence monthly weekday", "the first Thursday"),
        (2, "TH"): pgettext("recurrence monthly weekday", "the second Thursday"),
        (3, "TH"): pgettext("recurrence monthly weekday", "the third Thursday"),
        (4, "TH"): pgettext("recurrence monthly weekday", "the fourth Thursday"),
        (5, "TH"): pgettext("recurrence monthly weekday", "the fifth Thursday"),
        (-1, "TH"): pgettext("recurrence monthly weekday", "the last Thursday"),
        (1, "FR"): pgettext("recurrence monthly weekday", "the first Friday"),
        (2, "FR"): pgettext("recurrence monthly weekday", "the second Friday"),
        (3, "FR"): pgettext("recurrence monthly weekday", "the third Friday"),
        (4, "FR"): pgettext("recurrence monthly weekday", "the fourth Friday"),
        (5, "FR"): pgettext("recurrence monthly weekday", "the fifth Friday"),
        (-1, "FR"): pgettext("recurrence monthly weekday", "the last Friday"),
        (1, "SA"): pgettext("recurrence monthly weekday", "the first Saturday"),
        (2, "SA"): pgettext("recurrence monthly weekday", "the second Saturday"),
        (3, "SA"): pgettext("recurrence monthly weekday", "the third Saturday"),
        (4, "SA"): pgettext("recurrence monthly weekday", "the fourth Saturday"),
        (5, "SA"): pgettext("recurrence monthly weekday", "the fifth Saturday"),
        (-1, "SA"): pgettext("recurrence monthly weekday", "the last Saturday"),
        (1, "SU"): pgettext("recurrence monthly weekday", "the first Sunday"),
        (2, "SU"): pgettext("recurrence monthly weekday", "the second Sunday"),
        (3, "SU"): pgettext("recurrence monthly weekday", "the third Sunday"),
        (4, "SU"): pgettext("recurrence monthly weekday", "the fourth Sunday"),
        (5, "SU"): pgettext("recurrence monthly weekday", "the fifth Sunday"),
        (-1, "SU"): pgettext("recurrence monthly weekday", "the last Sunday"),
    }


def set_position_phrases() -> dict[int, str]:
    """The nth of a set of weekdays ("the last of %(days)s"), by position, in the active locale."""
    return {
        1: pgettext("recurrence set position", "the first of %(days)s"),
        2: pgettext("recurrence set position", "the second of %(days)s"),
        3: pgettext("recurrence set position", "the third of %(days)s"),
        4: pgettext("recurrence set position", "the fourth of %(days)s"),
        5: pgettext("recurrence set position", "the fifth of %(days)s"),
        -1: pgettext("recurrence set position", "the last of %(days)s"),
    }


def days_frame(days: str) -> str:
    """The days of a rule in their sentence frame: "on Monday and Thursday"."""
    return pgettext("recurrence days", "on %(days)s") % {"days": days}


def weekday_phrase(code: str) -> str:
    """``MO`` as "Monday", worded for the frame ``on %(days)s``."""
    return weekday_phrases()[code]


def nth_weekday_phrase(position: int, code: str) -> str | None:
    """``(2, "TU")`` as "the second Tuesday", or None for a position without its own phrase."""
    return nth_weekday_phrases().get((position, code))


def nth_weekday_fallback(position: int, day: str) -> str:
    """The nth *day* (a weekday name) for a position without its own phrase: "the Monday number 2 from the end".

    Worded with a number, so no ordinal has to agree with the weekday.
    """
    if position < 0:
        text = pgettext("recurrence nth weekday fallback", "the %(day)s number %(position)s from the end")
        return text % {"day": day, "position": -position}
    return pgettext("recurrence nth weekday fallback", "the %(day)s number %(position)s") % {
        "day": day,
        "position": position,
    }


def set_position_phrase(position: int, days: str) -> str:
    """The nth of *days* (already joined): "the last of Monday and Friday".

    A position without its own phrase is said by number, counted from the
    end when it is negative.
    """
    phrase = set_position_phrases().get(position)
    if phrase is not None:
        return phrase % {"days": days}
    if position < 0:
        text = pgettext("recurrence set position", "occurrence %(position)s from the end of %(days)s")
        return text % {"position": -position, "days": days}
    return pgettext("recurrence set position", "occurrence %(position)s of %(days)s") % {
        "position": position,
        "days": days,
    }
