"""A project's working hours, as the API takes and shows them and as ``projects.settings`` keeps them."""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from typing import Annotated, Any
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

MAX_HOLIDAYS = 400
#: A shorter day would make a long gap last for years.
MIN_DAY_MINUTES = 60

_Weekday = Annotated[StrictInt, Field(ge=1, le=7)]
_Clock = Annotated[str, Field(pattern=r"^(([01][0-9]|2[0-3]):[0-5][0-9]|24:00)$")]


@lru_cache
def _time_zones() -> frozenset[str]:
    return frozenset(available_timezones())  # reads the zone files each time


def minutes_of(clock: str) -> int:
    """``09:30`` as minutes after midnight."""
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


class WorkingHours(BaseModel):
    """The same hours on each working day. Without anything set: Monday to Friday, 09:00 to 18:00."""

    model_config = ConfigDict(extra="forbid")

    timezone: str | None = Field(
        default=None, max_length=64, description="An IANA time zone. Null: the time zone of the instance."
    )
    weekdays: list[_Weekday] = Field(
        default=[1, 2, 3, 4, 5], min_length=1, max_length=7, description="Working days: 1 is Monday, 7 is Sunday."
    )
    start: _Clock = Field(default="09:00", description="When a working day begins, HH:MM.")
    end: _Clock = Field(
        default="18:00", description="When it ends, on the same day and at least an hour later. 24:00 is midnight."
    )
    holidays: list[date] = Field(
        default_factory=list, max_length=MAX_HOLIDAYS, description="Days without working hours."
    )

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str | None) -> str | None:
        if value is not None and value not in _time_zones():
            raise ValueError("Unknown time zone")
        return value

    @field_validator("weekdays", "holidays")
    @classmethod
    def _each_once(cls, value: list[Any]) -> list[Any]:
        return sorted(set(value))

    @model_validator(mode="after")
    def _long_enough(self) -> WorkingHours:
        if minutes_of(self.end) - minutes_of(self.start) < MIN_DAY_MINUTES:
            raise ValueError("A working day ends at least an hour after it starts, on the same day")
        return self
