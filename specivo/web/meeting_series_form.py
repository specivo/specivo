"""The meeting series form of the web pages: what it posts, how that becomes a create or an update, and its errors.

The form posts plain fields (``name``, ``title``, ``date``, ``start_time``,
``timezone``, ``duration_minutes``, ``location``, ``visibility``,
``enabled``), the rule (``freq``, ``interval``, one ``byday`` per weekday,
``bymonthday``, ``bysetpos``, ``ends`` = ``never`` | ``count`` | ``until``
with ``count`` or ``until``), one ``participant`` per default participant
(``u:attendee:12`` a member, ``x:attendee:7`` a guest of the project, as on
the meeting form; a series names no new guest) and one ``topic`` per standing
topic (an issue key), each chip with its ``*_label``.

The date and time are wall-clock time in the chosen zone, the zone the rule
repeats in; ``until`` is a day in that zone, the last on which a meeting may
start. A form that fails validation comes back with what was typed and an
error by field.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, tzinfo
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError as PydanticValidationError

from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import recipient_timezone
from specivo.schemas.meeting_series import (
    MeetingSeriesCreate,
    MeetingSeriesUpdate,
    SeriesParticipantIn,
    SeriesRecurrence,
    SeriesRecurrenceIn,
)
from specivo.web.meeting_form import FormError, Person, person_chip, posted_people
from specivo.web.meeting_series_view import WEEKDAYS

if TYPE_CHECKING:
    from starlette.datastructures import FormData

    from specivo.schemas.meeting_series import MeetingSeriesOut

FREQS = ("daily", "weekly", "monthly", "yearly")
ENDS = ("never", "count", "until")
_FIELD_OF = {"dtstart": "start_time", "recurrence": "recurrence", "occurrence_at": ""}


@dataclass(frozen=True, slots=True)
class Topic:
    """One standing topic chip: the issue key it posts and what it shows."""

    key: str
    label: str


@dataclass(slots=True)
class SeriesForm:
    """The values of the form as text, as typed."""

    name: str = ""
    title: str = ""
    date: str = ""
    start_time: str = ""
    timezone: str = "UTC"
    duration_minutes: str = "60"
    location: str = ""
    visibility: str = "project"
    enabled: bool = True
    freq: str = "weekly"
    interval: str = "1"
    byday: list[str] = field(default_factory=list)
    bymonthday: str = ""
    bysetpos: str = ""
    ends: str = "never"
    count: str = ""
    until: str = ""
    lock_version: str = ""
    people: list[Person] = field(default_factory=list)
    hidden_people: int = 0
    topics: list[Topic] = field(default_factory=list)
    #: Standing topics the editor may not see: shown as a count, never posted; the service keeps them.
    hidden_topics: int = 0

    def rule_state(self) -> dict[str, Any]:
        """The rule fields as the recurrence controls' Alpine state starts them (``recurrenceControls``)."""
        return {
            "freq": self.freq,
            "rrule_interval": self.interval,
            "byday": list(self.byday),
            "bymonthday": self.bymonthday,
            "bysetpos": self.bysetpos,
            "ends": self.ends,
            "count": self.count,
            "until": self.until,
        }


def blank_form(zone: str) -> SeriesForm:
    return SeriesForm(timezone=zone)


def _numbers(values: list[int] | None) -> str:
    return ", ".join(str(v) for v in values or [])


def _rule_fields(rule: SeriesRecurrence, zone: tzinfo) -> dict[str, Any]:
    """The rule's form fields; ``until`` as the day in the series' zone."""
    ends = "count" if rule.count else "until" if rule.until else "never"
    return {
        "freq": rule.freq,
        "interval": str(rule.interval),
        "byday": [d for d in rule.byday or [] if d in WEEKDAYS],
        "bymonthday": _numbers(rule.bymonthday),
        "bysetpos": _numbers(rule.bysetpos),
        "ends": ends,
        "count": str(rule.count or ""),
        "until": rule.until.astimezone(zone).date().isoformat() if rule.until is not None else "",
    }


def hidden_people(out: MeetingSeriesOut) -> int:
    """The series' participants the reader sees as "Someone": shown as a count, never posted; the service keeps them."""
    return sum(1 for p in out.participants if p.user is not None and p.user.id is None)


def form_from_series(out: MeetingSeriesOut) -> SeriesForm:
    """The form of an existing series: its start and ``until`` in its own zone."""
    zone = recipient_timezone(out.timezone)
    starts = out.dtstart.astimezone(zone)
    people = [p for p in (person_chip(x) for x in out.participants) if p is not None]
    return SeriesForm(
        name=out.name,
        title=out.title if out.title != out.name else "",
        date=starts.date().isoformat(),
        start_time=starts.strftime("%H:%M"),
        timezone=out.timezone,
        duration_minutes=str(out.duration_minutes),
        location=out.location or "",
        visibility=out.visibility,
        enabled=out.enabled,
        lock_version=str(out.lock_version),
        people=people,
        hidden_people=hidden_people(out),
        topics=[Topic(t.issue_ref, f"{t.issue_ref} {t.subject}") for t in out.topics],
        hidden_topics=out.hidden_topics,
        **_rule_fields(out.recurrence, zone),
    )


def _text(data: FormData, name: str, default: str = "") -> str:
    value = data.get(name)
    text = value.strip() if isinstance(value, str) else ""
    return text or default


def _topics(data: FormData) -> list[Topic]:
    keys = [k.strip() for k in data.getlist("topic") if isinstance(k, str) and k.strip()]
    labels = [t for t in data.getlist("topic_label") if isinstance(t, str)]
    labels += [""] * (len(keys) - len(labels))
    seen: dict[str, Topic] = {}
    for key, label in zip(keys, labels, strict=False):
        seen.setdefault(key.upper(), Topic(key.upper(), label.strip() or key.upper()))
    return list(seen.values())


def read_form(data: FormData, hidden_people: int = 0, hidden_topics: int = 0) -> SeriesForm:
    """The posted form, as typed; participants whose token is malformed or new guests are dropped."""
    posted_days = {v for v in data.getlist("byday") if isinstance(v, str)}
    ends = _text(data, "ends")
    return SeriesForm(
        name=_text(data, "name"),
        title=_text(data, "title"),
        date=_text(data, "date"),
        start_time=_text(data, "start_time"),
        timezone=_text(data, "timezone", "UTC"),
        duration_minutes=_text(data, "duration_minutes"),
        location=_text(data, "location"),
        visibility=_text(data, "visibility", "project"),
        enabled=bool(_text(data, "enabled")),
        freq=_text(data, "freq", "weekly"),
        interval=_text(data, "interval", "1"),
        byday=[d for d in WEEKDAYS if d in posted_days],
        bymonthday=_text(data, "bymonthday"),
        bysetpos=_text(data, "bysetpos"),
        ends=ends if ends in ENDS else "never",
        count=_text(data, "count"),
        until=_text(data, "until"),
        lock_version=_text(data, "lock_version"),
        people=[p for p in posted_people(data) if p.kind in ("u", "x")],
        hidden_people=hidden_people,
        topics=_topics(data),
        hidden_topics=hidden_topics,
    )


# ---------------------------------------------------------------------------
# Form to request
# ---------------------------------------------------------------------------


def _int(value: str, name: str, message: str, *, low: int = 1, high: int = MAX_DB_INT) -> int:
    if not value.removeprefix("-").isdecimal() or len(value) > 10 or not low <= int(value) <= high:
        raise FormError({name: message})
    return int(value)


def _int_list(value: str, name: str, message: str, *, low: int, high: int) -> list[int] | None:
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        return None
    numbers = [_int(p, name, message, low=low, high=high) for p in parts]
    if 0 in numbers:
        raise FormError({name: message})
    return numbers


def _start(form: SeriesForm) -> datetime:
    try:
        day = date.fromisoformat(form.date)
    except ValueError:
        raise FormError({"date": _("Enter the date of the first meeting.")}) from None
    if not form.start_time:
        raise FormError({"start_time": _("Enter the time the meetings start.")})
    try:
        return datetime.combine(day, time.fromisoformat(form.start_time))
    except ValueError:
        raise FormError({"start_time": _("Enter a time such as 10:00.")}) from None


def _end(form: SeriesForm) -> dict[str, Any]:
    if form.ends == "count":
        return {"count": _int(form.count, "count", _("Enter how many meetings, from 1 to 10000."), high=10_000)}
    if form.ends == "until":
        try:
            day = date.fromisoformat(form.until)
        except ValueError:
            raise FormError({"until": _("Enter the last day a meeting may take place.")}) from None
        return {"until": datetime.combine(day, time(23, 59, 59))}
    return {}


def rule(form: SeriesForm) -> SeriesRecurrenceIn:
    """The rule the form describes; a part that cannot be read is the form's error on that field."""
    if form.freq not in FREQS:
        raise FormError({"freq": _("Choose how often the series repeats.")})
    interval = _int(form.interval, "interval", _("Enter a whole number from 1 to 1000."), high=1000)
    monthly = form.freq == "monthly"
    nth = form.freq in ("monthly", "yearly")
    parts: dict[str, Any] = {
        "freq": form.freq,
        "interval": interval,
        "byday": list(form.byday) if form.freq != "daily" and form.byday else None,
        "bymonthday": _int_list(
            form.bymonthday, "bymonthday", _("Enter days from 1 to 31, or -1 for the last day."), low=-31, high=31
        )
        if monthly
        else None,
        "bysetpos": _int_list(form.bysetpos, "bysetpos", _("Enter positions such as 1, 2 or -1."), low=-366, high=366)
        if nth
        else None,
        **_end(form),
    }
    try:
        return SeriesRecurrenceIn(**parts)
    except PydanticValidationError:
        raise FormError({"recurrence": _("Check the repeat settings.")}) from None


def _participants(form: SeriesForm) -> list[SeriesParticipantIn]:
    entries = []
    for person in form.people:
        _kind, _role, value = person.token.split(":", 2)
        number = int(value) if value.isdecimal() and len(value) <= 10 and int(value) <= MAX_DB_INT else 0
        try:
            if person.kind == "u":
                entries.append(SeriesParticipantIn(user_id=number, role=person.role))
            else:
                entries.append(SeriesParticipantIn(external_participant_id=number, role=person.role))
        except PydanticValidationError:
            raise FormError(
                {"participants": _("A participant could not be read; remove it and add it again.")}
            ) from None
    return entries


def _fields(form: SeriesForm) -> dict[str, Any]:
    duration = _int(
        form.duration_minutes, "duration_minutes", _("Enter the length in minutes, from 1 to 1440."), high=1440
    )
    return {
        "name": form.name,
        "title": form.title or None,
        "dtstart": _start(form),
        "timezone": form.timezone,
        "duration_minutes": duration,
        "location": form.location or None,
        "visibility": form.visibility,
        "enabled": form.enabled,
        "recurrence": rule(form),
        "participants": _participants(form),
        "topics": [t.key for t in form.topics],
    }


def _message_for(name: str) -> str:
    messages = {
        "name": _("Enter a name of at most 255 characters."),
        "title": _("Enter a title of at most 255 characters."),
        "timezone": _("Choose a time zone from the list, such as Asia/Bangkok."),
        "location": _("The location is too long."),
        "visibility": _("Choose who may open the series."),
        "duration_minutes": _("Enter the length in minutes, from 1 to 1440."),
        "topics": _("A standing topic could not be read; remove it and add it again."),
        "participants": _("A participant could not be read; remove it and add it again."),
    }
    return messages.get(name, _("Check this field."))


def _schema_errors(exc: PydanticValidationError) -> dict[str, str]:
    errors: dict[str, str] = {}
    for error in exc.errors():
        loc = error.get("loc") or ("",)
        name = _FIELD_OF.get(str(loc[0]), str(loc[0]))
        errors.setdefault(name, _message_for(name))
    return errors


def to_create(form: SeriesForm) -> MeetingSeriesCreate:
    """The create request of *form*; a :class:`FormError` names what to fix."""
    fields = _fields(form)
    try:
        return MeetingSeriesCreate(**fields)
    except PydanticValidationError as exc:
        raise FormError(_schema_errors(exc)) from None


def to_update(form: SeriesForm) -> MeetingSeriesUpdate:
    """The update request of *form* (every field it shows, with its ``lock_version``)."""
    fields = _fields(form)
    if not fields["title"]:
        fields["title"] = ""
    lock_version = int(form.lock_version) if form.lock_version.isdecimal() else -1
    try:
        return MeetingSeriesUpdate(**fields, lock_version=lock_version)
    except PydanticValidationError as exc:
        raise FormError(_schema_errors(exc)) from None


def service_errors(exc: AppError) -> dict[str, str]:
    """A service refusal as the form's errors: on the field it names, else on the whole form."""
    name = exc.field or ""
    return {_FIELD_OF.get(name, name): exc.message}
