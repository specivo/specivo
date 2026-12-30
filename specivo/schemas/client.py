"""Clients in the REST API."""

from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from specivo.conversations.api import clean_name
from specivo.models.client import KEY_MAX, NAME_MAX, NOTES_MAX

#: The most projects one call links a client to.
MAX_PROJECTS = 200
#: Soft hyphen, grapheme joiner and Hangul filler: invisible, and left in by the cleaning of transcripts.
_INVISIBLE = dict.fromkeys((0xAD, 0x34F, 0x3164))


def _one_line(value: str) -> str:
    """The name on one line, composed (NFC) and without most invisible and all direction characters."""
    line = unicodedata.normalize("NFC", clean_name(value.translate(_INVISIBLE)))
    if not line:
        raise ValueError("The name cannot be blank")
    if len(line) > NAME_MAX:  # composing makes some characters longer
        raise ValueError(f"The name can have at most {NAME_MAX} characters")
    return line


def _notes(value: str | None) -> str | None:
    return (value or "").strip() or None


Name = Annotated[str, Field(min_length=1, max_length=NAME_MAX), AfterValidator(_one_line)]
Key = Annotated[str, Field(min_length=1, max_length=KEY_MAX, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
Notes = Annotated[str | None, Field(max_length=NOTES_MAX), AfterValidator(_notes)]


ProjectKey = Annotated[str, Field(min_length=1, max_length=128)]


class ClientProjectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: ProjectKey = Field(description="A project's key")
    dedicated: bool = Field(
        default=False, description="The project exists for this client alone, so all of its issues are the client's"
    )


def _unique(projects: list[ClientProjectIn]) -> list[ClientProjectIn]:
    if len({p.key.strip().upper() for p in projects}) != len(projects):
        raise ValueError("Name each project once")
    return projects


Projects = Annotated[list[ClientProjectIn], Field(min_length=1, max_length=MAX_PROJECTS), AfterValidator(_unique)]


class ClientCreate(BaseModel):
    """``POST /clients/``: a client of at least one project where the caller may manage clients."""

    model_config = ConfigDict(extra="forbid")

    name: Name
    key: Key | None = Field(default=None, description="For URLs; made from the name when left out. It never changes")
    notes: Notes = None
    projects: Projects
    home_project: ProjectKey | None = Field(
        default=None,
        description="The one of ``projects`` whose client managers may change the client; the first when left out",
    )


class ClientUpdate(BaseModel):
    """``PATCH /clients/{key}/``: only the fields sent change; ``lock_version`` is required (409 when stale)."""

    model_config = ConfigDict(extra="forbid")

    lock_version: int
    name: Name | None = None
    notes: Notes = None
    archived: bool | None = Field(default=None, description="true hides the client from lists and pickers")
    home_project: ProjectKey | None = Field(
        default=None, description="Another of the client's projects, where the caller may manage clients too"
    )

    @model_validator(mode="after")
    def _required_stay_set(self) -> Self:
        for name in ("name", "archived", "home_project"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


class ClientProjectsReplace(BaseModel):
    """``PUT /clients/{key}/projects/``: the whole new list, with the home project.

    Projects the caller cannot see stay linked.
    """

    model_config = ConfigDict(extra="forbid")

    projects: Projects
    lock_version: int = Field(description="The version the list was read at; 409 if the client changed since")


class ClientProjectOut(BaseModel):
    key: str
    name: str
    dedicated: bool


class ClientOut(BaseModel):
    """A client, with the projects of it that the caller may see."""

    id: int
    key: str
    name: str
    notes: str | None = Field(description="Only for those who may manage the client; null for others")
    can_manage: bool = Field(description="Whether the caller may change the client")
    archived_at: datetime | None
    projects: list[ClientProjectOut]
    home_project: str | None = Field(
        description="The project whose client managers may change the client, by key; null if the caller cannot see it"
    )
    has_home: bool = Field(description="false once the home project is deleted: only an administrator can change it")
    lock_version: int
    created_at: datetime
    updated_at: datetime


class ProjectClientOut(BaseModel):
    """A client of one project, as pickers need it."""

    id: int
    key: str
    name: str
    dedicated: bool
    archived_at: datetime | None
