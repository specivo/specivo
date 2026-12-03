"""People and transcript status as conversations return them; core's meeting schemas use the same classes."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

TranscriptStatus = Literal["none", "imported", "verified"]


class ExternalParticipantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str | None = None
    organisation: str | None = None


class ParticipantUserOut(BaseModel):
    """A user participant; ``id`` and ``login`` are null ("Someone") for a user the reader may not list."""

    id: int | None
    login: str | None
    name: str
