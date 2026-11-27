"""Schemas of the realtime ticket endpoint."""

from __future__ import annotations

from pydantic import BaseModel, Field


class RealtimeTicketOut(BaseModel):
    """A single-use ticket for the first message on the WebSocket."""

    ticket: str = Field(description="Send it in the payload of the `auth` message; it works once.")
    expires_in: int = Field(description="Seconds until the ticket expires.")
