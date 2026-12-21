"""Evidence trail of an agent's write (``GET /api/v1/evidence-trail/``)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from specivo.services.evidence_trail import Trail, TrailEntry


class EvidenceTrailEntryOut(BaseModel):
    """One step the agent session made before the write, newest first."""

    at: datetime
    kind: Literal["search", "read", "write"] = Field(description="search, read, or an earlier write")
    action: str = Field(description="The MCP tool (with its op), else the audit event type")
    target: str | None = Field(None, description="The ref or key the step named (issue, wiki page, route)")
    query: str | None = Field(None, description="A search's text, when you may read it")
    query_hidden: bool = Field(False, description="A search whose text you may not read")
    mode: str | None = None
    result_count: int | None = None
    opened: list[str] = Field(
        default_factory=list, description="Results of this search the agent read later in the trail"
    )
    boundary: bool = Field(False, description="The previous write to the same item: the trail starts here")

    @classmethod
    def of(cls, entry: TrailEntry) -> EvidenceTrailEntryOut:
        return cls(
            at=entry.at,
            kind=entry.kind,
            action=entry.action,
            target=entry.target,
            query=entry.query,
            query_hidden=entry.query_hidden,
            mode=entry.mode,
            result_count=entry.result_count,
            opened=list(entry.opened),
            boundary=entry.boundary,
        )


class EvidenceTrailOut(BaseModel):
    """What an agent session searched and read in Specivo before a write."""

    ref: str = Field(description="The write: an issue, a comment or history entry, a wiki page, a decision")
    written_at: datetime
    agent_session_id: int = Field(description="The connection window (agent_sessions.id) the write came through")
    session_id: int | None = Field(
        None, description="The agent session (read model id) you may open in the project, if any"
    )
    entries: list[EvidenceTrailEntryOut]
    hidden: bool = Field(description="Some steps are not shown because you may not see what they name")
    truncated: bool = Field(description="Older steps exist beyond the trail's limit")
    retention_days: int = Field(description="How far back a trail reaches")

    @classmethod
    def of(cls, trail: Trail) -> EvidenceTrailOut:
        return cls(
            ref=trail.write.ref,
            written_at=trail.write.at,
            agent_session_id=trail.write.agent_session_id or 0,
            session_id=trail.session_row_id,
            entries=[EvidenceTrailEntryOut.of(e) for e in trail.entries],
            hidden=trail.hidden,
            truncated=trail.truncated,
            retention_days=trail.retention_days,
        )
