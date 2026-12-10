"""Request and response bodies of a project's glossary (``/api/v1/projects/{key}/glossary/``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.services.glossary_terms import DESCRIPTION_MAX, TERM_MAX

ConceptKind = Literal["feature", "external_system", "decision", "term"]
#: Aliases one request may name; the service refuses more than a concept may hold (422 ``glossary_limit``).
ALIASES_MAX = 200


class AliasIn(BaseModel):
    """An alias, with ``match_case`` for a short acronym that must match as written (such as "CI")."""

    model_config = ConfigDict(extra="forbid")

    term: str = Field(min_length=1, max_length=TERM_MAX + 50)
    match_case: bool = False


def _aliases(values: list[str | AliasIn] | None) -> list[AliasIn] | None:
    if values is None:
        return None
    return [AliasIn(term=v) if isinstance(v, str) else v for v in values]


class _Description(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("description", check_fields=False)
    @classmethod
    def _description(cls, value: str | None) -> str | None:
        """A blank description is none."""
        return None if value is None or not value.strip() else value


class GlossaryConceptCreate(_Description):
    """``POST /projects/{key}/glossary/``: a curated concept with its aliases (strings or ``AliasIn``)."""

    name: str = Field(min_length=1, max_length=TERM_MAX + 50)
    kind: ConceptKind = "term"
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX)
    match_case: bool = Field(default=False, description="Whether the name matches only as written")
    aliases: list[str | AliasIn] = Field(default_factory=list, max_length=ALIASES_MAX)

    def alias_list(self) -> list[AliasIn]:
        return _aliases(self.aliases) or []


class GlossaryConceptUpdate(_Description):
    """``PATCH /projects/{key}/glossary/{id}/``: the fields given change.

    ``aliases`` replaces every alias; ``add_aliases`` and ``remove_aliases``
    change some (not together with ``aliases``). A ``description`` of null or
    blank clears it.
    """

    name: str | None = Field(default=None, min_length=1, max_length=TERM_MAX + 50)
    kind: ConceptKind | None = None
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX)
    match_case: bool | None = None
    aliases: list[str | AliasIn] | None = Field(default=None, max_length=ALIASES_MAX)
    add_aliases: list[str | AliasIn] | None = Field(default=None, max_length=ALIASES_MAX)
    remove_aliases: list[str] | None = Field(default=None, max_length=ALIASES_MAX)

    @model_validator(mode="after")
    def _one_way(self) -> GlossaryConceptUpdate:
        if self.aliases is not None and (self.add_aliases is not None or self.remove_aliases is not None):
            raise ValueError("Give aliases, or add_aliases and remove_aliases, not both")
        return self

    def alias_list(self) -> list[AliasIn] | None:
        return _aliases(self.aliases)

    def added(self) -> list[AliasIn]:
        return _aliases(self.add_aliases) or []


class GlossaryMerge(BaseModel):
    """``POST /projects/{key}/glossary/{id}/merge/``: merge this concept into the curated concept ``into``."""

    model_config = ConfigDict(extra="forbid")

    into: int = Field(gt=0, le=2_147_483_647)


class TermOut(BaseModel):
    term: str
    match_case: bool
    primary: bool


class CurationOut(BaseModel):
    """Who curated a concept: ``origin`` person or agent, ``by``, the agent, and for whom (or autonomous)."""

    origin: str
    by: str | None = None
    agent: dict[str, str] | None = None
    on_behalf_of: str | None = None
    autonomous: bool = False
    label: str | None = None


class GlossaryConceptOut(BaseModel):
    """A concept of the glossary as the reader may see it.

    ``mention_count`` counts mentions in sources the reader may see (at or
    above the project's confidence threshold); ``curated`` false is an
    extracted concept, shown only to a reader who may see where it was found.
    """

    id: int
    ref: str
    name: str
    kind: str
    description: str | None = None
    curated: bool
    curated_at: datetime | None = None
    curation: CurationOut | None = None
    archived: bool
    archived_at: datetime | None = None
    terms: list[TermOut]
    mention_count: int
    created_at: datetime
    updated_at: datetime


class MentionSourceOut(BaseModel):
    type: str
    ref: str
    title: str
    url: str | None = None


class GlossaryMentionOut(BaseModel):
    """One mention of a concept in an issue or a page the reader may see."""

    id: str
    source: MentionSourceOut
    passage: str
    confidence: float
    match_count: int
    provenance: dict[str, Any] | None = None


class GlossaryMatchCountOut(BaseModel):
    """How many issues and wiki pages you may see a term would match (``GET .../glossary/match-count/``)."""

    term: str
    match_case: bool
    count: int
    issues: int
    wiki_pages: int
    capped: bool = Field(False, description="True when the scan stopped at its row limit: the counts are a floor")
