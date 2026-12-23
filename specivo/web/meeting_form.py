"""The meeting form of the web pages: what it posts, how that becomes a create or an update, and its errors.

The form posts plain fields (``title``, ``date``, ``start_time``,
``end_time``, ``end_date``, ``timezone``, ``location``, ``visibility``, ``status``,
``fixed_version_id``, ``sprint_id``, ``agenda``) and one ``participant``
field per person, each with a ``participant_label`` beside it (what the
chip shows when the form comes back with an error). A participant is
written ``kind:role:value``:

- ``u:attendee:12``: a user, by id;
- ``x:attendee:7``: an external participant of the project, by id;
- ``n:attendee:Somchai Wong``: a person by name (found ignoring case, or added).

The date and times are local times in the chosen zone; the service turns them
into UTC instants. The end is on the start's day, or on the next one when its
time is not after the start (23:30 to 00:30), unless an end date is given: a
meeting that ends on a later day (a two-day workshop, 30 hours) names it, and
the form of such a meeting comes back with it filled in. A form that fails validation comes back with what was
typed and an error by field.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError as PydanticValidationError

from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import recipient_timezone
from specivo.schemas.meeting import MEETING_YEARS, MeetingCreate, MeetingUpdate, ParticipantIn

if TYPE_CHECKING:
    from starlette.datastructures import FormData

    from specivo.models.meeting import Meeting
    from specivo.schemas.meeting import ParticipantOut

#: Form fields a service or schema error may name, by the field name it uses.
_FIELD_OF = {
    "starts_at": "start_time",
    "ends_at": "end_time",
    "participants": "participants",
    "fixed_version_id": "fixed_version_id",
    "sprint_id": "sprint_id",
}
_KINDS = ("u", "x", "n")
_ROLES = ("organizer", "attendee")


class FormError(Exception):
    """The form cannot be saved; ``errors`` maps a field (or "" for the whole form) to a message."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__(", ".join(errors))
        self.errors = errors


@dataclass(frozen=True, slots=True)
class Person:
    """One participant chip: the posted token, its label, and whether it can be removed (a hidden user cannot)."""

    token: str
    label: str
    role: str = "attendee"
    kind: str = "u"


@dataclass(slots=True)
class MeetingForm:
    """The values of the form as text, as typed."""

    title: str = ""
    date: str = ""
    start_time: str = ""
    end_time: str = ""
    end_date: str = ""
    timezone: str = "UTC"
    location: str = ""
    visibility: str = "project"
    status: str = "scheduled"
    fixed_version_id: str = ""
    sprint_id: str = ""
    agenda: str = ""
    lock_version: str = ""
    people: list[Person] = field(default_factory=list)
    #: Users the reader sees as "Someone": shown, never posted; the service keeps them.
    hidden_people: int = 0


def blank_form(zone: str) -> MeetingForm:
    return MeetingForm(timezone=zone)


def person_chip(participant: ParticipantOut) -> Person | None:
    if participant.external is not None:
        return Person(
            f"x:{participant.role}:{participant.external.id}", participant.external.name, participant.role, "x"
        )
    user = participant.user
    if user is None or user.id is None:
        return None
    return Person(f"u:{participant.role}:{user.id}", user.name, participant.role, "u")


_A_DAY = timedelta(hours=24)


def _minute(value: datetime) -> datetime:
    """A local time as the form writes it: naive, to the minute."""
    return value.replace(tzinfo=None, second=0, microsecond=0)


def _needed_end_date(starts: datetime, ends: datetime | None) -> str:
    """The end date the form shows: only for a meeting of 24 hours or more, which the times alone cannot rebuild.

    Shorter ones end on the start's day or the next (23:30 to 00:30) and keep it empty, so moving the
    date of an overnight meeting moves its end too.
    """
    if ends is None:
        return ""
    start, end = _minute(starts), _minute(ends)
    return end.date().isoformat() if end - start >= _A_DAY else ""


def form_from_meeting(meeting: Meeting, participants: list[ParticipantOut]) -> MeetingForm:
    """The form of an existing meeting: its date and times in its own zone."""
    zone = recipient_timezone(meeting.timezone)
    starts = meeting.starts_at.astimezone(zone)
    ends = meeting.ends_at.astimezone(zone) if meeting.ends_at is not None else None
    people = [p for p in (person_chip(x) for x in participants) if p is not None]
    return MeetingForm(
        title=meeting.title,
        date=starts.date().isoformat(),
        start_time=starts.strftime("%H:%M"),
        end_time=ends.strftime("%H:%M") if ends is not None else "",
        end_date=_needed_end_date(starts, ends),
        timezone=meeting.timezone,
        location=meeting.location or "",
        visibility=meeting.visibility,
        status=meeting.status,
        fixed_version_id=str(meeting.fixed_version_id or ""),
        sprint_id=str(meeting.sprint_id or ""),
        agenda=meeting.agenda or "",
        lock_version=str(meeting.lock_version),
        people=people,
        hidden_people=len(participants) - len(people),
    )


def _text(data: FormData, name: str) -> str:
    value = data.get(name)
    return value.strip() if isinstance(value, str) else ""


def _person_of(token: str, label: str) -> Person | None:
    kind, _sep, rest = token.partition(":")
    role, _sep, value = rest.partition(":")
    if kind not in _KINDS or role not in _ROLES or not value.strip():
        return None
    return Person(token, label.strip() or value, role, kind)


def posted_people(data: FormData) -> list[Person]:
    tokens = [t for t in data.getlist("participant") if isinstance(t, str)]
    labels = [t for t in data.getlist("participant_label") if isinstance(t, str)]
    labels += [""] * (len(tokens) - len(labels))
    found = (_person_of(token, label) for token, label in zip(tokens, labels, strict=False))
    return [p for p in found if p is not None]


def read_form(data: FormData, hidden_people: int = 0) -> MeetingForm:
    """The posted form, as typed; participants whose token is malformed are dropped."""
    agenda = data.get("agenda")
    return MeetingForm(
        title=_text(data, "title"),
        date=_text(data, "date"),
        start_time=_text(data, "start_time"),
        end_time=_text(data, "end_time"),
        end_date=_text(data, "end_date"),
        timezone=_text(data, "timezone") or "UTC",
        location=_text(data, "location"),
        visibility=_text(data, "visibility") or "project",
        status=_text(data, "status") or "scheduled",
        fixed_version_id=_text(data, "fixed_version_id"),
        sprint_id=_text(data, "sprint_id"),
        agenda=agenda if isinstance(agenda, str) else "",
        lock_version=_text(data, "lock_version"),
        people=posted_people(data),
        hidden_people=hidden_people,
    )


def posted_id(value: str) -> int | None:
    """A posted id as a number; anything else (empty, text, out of the database's range) is None."""
    if not value.isdecimal() or len(value) > 10 or int(value) > MAX_DB_INT:
        return None
    return int(value)


def _entry(person: Person) -> ParticipantIn:
    _kind, _role, value = person.token.split(":", 2)
    if person.kind == "n":
        return ParticipantIn(external_name=value, role=person.role)
    number = posted_id(value) or 0
    if person.kind == "u":
        return ParticipantIn(user_id=number, role=person.role)
    return ParticipantIn(external_participant_id=number, role=person.role)


def participants(form: MeetingForm) -> list[ParticipantIn]:
    """The participants the form names; a malformed one is the form's error."""
    try:
        return [_entry(p) for p in form.people]
    except PydanticValidationError as exc:
        raise FormError({"participants": _("A participant could not be read; remove it and add it again.")}) from exc


#: Years a date of the form may have: far ones would overflow when turned into UTC.
_YEARS = MEETING_YEARS


def _read_date(value: str) -> date | None:
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return day if day.year in _YEARS else None


def _parse_date(form: MeetingForm) -> date:
    day = _read_date(form.date)
    if day is None:
        raise FormError({"date": _("Enter the date of the meeting.")})
    return day


def _read_time(value: str, name: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError:
        raise FormError({name: _("Enter a time such as 10:00.")}) from None


def _start_time(form: MeetingForm) -> time:
    if not form.start_time:
        raise FormError({"start_time": _("Enter the time the meeting starts.")})
    return _read_time(form.start_time, "start_time")


def _end_time(form: MeetingForm) -> time | None:
    return _read_time(form.end_time, "end_time") if form.end_time else None


def _optional_id(value: str, name: str) -> int | None:
    if not value:
        return None
    number = posted_id(value)
    if number is None:
        raise FormError({name: _("Choose one of the listed options.")})
    return number


def _end_day(form: MeetingForm, day: date) -> date | None:
    """The end date the form names, if any; one that cannot be read or is before the start's is an error."""
    if not form.end_date:
        return None
    end_day = _read_date(form.end_date)
    if end_day is None:
        raise FormError({"end_date": _("Enter the date the meeting ends, or leave it empty.")})
    if end_day < day:
        raise FormError({"end_date": _("The end date must not be before the date of the meeting.")})
    if not form.end_time:
        raise FormError({"end_time": _("Enter the time the meeting ends on its end date.")})
    return end_day


def _end_at(day: date, start: time, end: time | None, end_day: date | None) -> datetime | None:
    """The end on *end_day* when given; else on the start's day, or the next one when not after the start."""
    if end is None:
        return None
    if end_day is not None:
        return datetime.combine(end_day, end)
    ends = datetime.combine(day, end)
    return ends + timedelta(days=1) if end <= start else ends


def _fields(form: MeetingForm) -> dict[str, Any]:
    """The schema fields of the form; a date or time that cannot be read is a :class:`FormError`."""
    day = _parse_date(form)
    start = _start_time(form)
    end = _end_time(form)
    end_day = _end_day(form, day)
    return {
        "title": form.title,
        "starts_at": datetime.combine(day, start),
        "ends_at": _end_at(day, start, end, end_day),
        "timezone": form.timezone,
        "location": form.location or None,
        "visibility": form.visibility,
        "status": form.status,
        "fixed_version_id": _optional_id(form.fixed_version_id, "fixed_version_id"),
        "sprint_id": _optional_id(form.sprint_id, "sprint_id"),
        "agenda": form.agenda.strip() or None,
    }


def _schema_errors(exc: PydanticValidationError) -> dict[str, str]:
    errors: dict[str, str] = {}
    for error in exc.errors():
        loc = error.get("loc") or ("",)
        name = str(loc[0])
        target = _FIELD_OF.get(name, name)
        errors.setdefault(target, _message_for(target))
    return errors


def _message_for(name: str) -> str:
    messages = {
        "title": _("Enter a title of at most 255 characters."),
        "timezone": _("Choose a time zone from the list, such as Asia/Bangkok."),
        "location": _("The location is too long."),
        "visibility": _("Choose who may open the meeting."),
        "status": _("Choose a status."),
        "agenda": _("The agenda is too long."),
        "participants": _("A participant could not be read; remove it and add it again."),
    }
    return messages.get(name, _("Check this field."))


def to_create(form: MeetingForm) -> MeetingCreate:
    """The create request of *form*; a :class:`FormError` names what to fix."""
    entries = participants(form)
    try:
        return MeetingCreate(**_fields(form), participants=entries)
    except PydanticValidationError as exc:
        raise FormError(_schema_errors(exc)) from None


def to_update(form: MeetingForm) -> MeetingUpdate:
    """The update request of *form* (every field it shows, with its ``lock_version``)."""
    lock_version = int(form.lock_version) if form.lock_version.isdecimal() else -1
    try:
        return MeetingUpdate(**_fields(form), lock_version=lock_version)
    except PydanticValidationError as exc:
        raise FormError(_schema_errors(exc)) from None


def service_errors(exc: AppError) -> dict[str, str]:
    """A service refusal as the form's errors: on the field it names, else on the whole form."""
    name = _FIELD_OF.get(exc.field or "", exc.field or "")
    return {name: exc.message}
