"""Schemas of ``GET /projects/{key}/who-knows/``: people ranked by their edges to an item's neighbourhood."""

from __future__ import annotations

from pydantic import BaseModel, Field


class WhoKnowsEvidenceOut(BaseModel):
    ref: str = Field(description="An issue (ACME-12) or wiki page (wiki:ACME/slug) of the neighbourhood")
    kinds: list[str] = Field(
        description="The person's edges to it: assigned_to, authored, edited, commented, logged_time"
    )


class WhoKnowsPersonOut(BaseModel):
    user: str = Field(description="user:<login>, a ref specivo_get_links and GET /links/ read")
    login: str
    name: str
    active: bool | None = Field(
        description=(
            "False for a user who can no longer sign in (locked or deactivated); null when you may not list "
            "every user, so the status is not shown"
        )
    )
    score: int = Field(description="Sum of edge weights: assignee 3, author 2, wiki editor 2, commenter 1, time 1")
    evidence: list[WhoKnowsEvidenceOut]


class WhoKnowsOut(BaseModel):
    project: str
    ref: str | None = Field(description="The ref asked about, or null for a query")
    query: str | None = Field(description="The topic searched, or null for a ref")
    kinds: list[str] = Field(description="The edge kinds that counted: the project's people edges and the assignee")
    items: int = Field(description="How many issues and wiki pages you may see were looked at")
    truncated: bool = Field(
        description=(
            "True when an item had more people than one read takes (2000 per item and kind): "
            "the ranking is over the people read"
        )
    )
    people: list[WhoKnowsPersonOut] = Field(description="Best first; empty for an anonymous reader")
