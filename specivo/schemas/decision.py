"""Request and response bodies of the decision log (``/api/v1/projects/{key}/decisions/``)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.models.decision import DECIDER_NAME_MAX, TITLE_MAX
from specivo.schemas.excerpt import ExcerptPartOut, SelectionIn

#: The longest statement or rationale (Markdown), as for other long texts.
TEXT_MAX = 100_000
#: The most deciders one decision lists.
MAX_DECIDERS = 50
#: The longest ref a source or link target takes.
REF_MAX = 512

DecisionStatus = Literal["proposed", "accepted", "superseded", "rejected"]
#: What a write may set: ``superseded`` comes only from superseding.
SettableStatus = Literal["proposed", "accepted", "rejected"]
#: A list filter: a status, or ``current`` (proposed and accepted).
StatusFilter = Literal["proposed", "accepted", "superseded", "rejected", "current"]
LinkType = Literal["implemented_by", "documented_in", "relates"]


class DeciderIn(BaseModel):
    """Who decided: a user by ``login``, or a ``name`` for someone without an account (exactly one)."""

    model_config = ConfigDict(extra="forbid")

    login: str | None = Field(default=None, min_length=1, max_length=255)
    name: str | None = Field(default=None, min_length=1, max_length=DECIDER_NAME_MAX)

    @field_validator("login", "name")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return None if value is None else value.strip() or None

    @model_validator(mode="after")
    def _exactly_one(self) -> DeciderIn:
        if (self.login is None) == (self.name is None):
            raise ValueError("Give a decider's login or name, not both")
        return self


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("title", check_fields=False)
    @classmethod
    def _title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("The title must not be empty")
        return value

    @field_validator("rationale", check_fields=False)
    @classmethod
    def _rationale(cls, value: str | None) -> str | None:
        """A blank rationale is none, on create and on update alike."""
        return None if value is None or not value.strip() else value

    @field_validator("statement", check_fields=False)
    @classmethod
    def _statement(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("The statement must not be empty")
        return value


class DecisionCreate(_Fields):
    """``POST /projects/{key}/decisions/``.

    ``source`` is where it was decided: an issue (``ACME-12``), a comment
    (``ACME-12#3``, ``wiki:ACME/slug#2``), a wiki page (``wiki:ACME/slug``),
    a meeting (``meeting:ACME/4``) or a passage of it (``meeting:ACME/4#p20``).
    """

    title: str = Field(min_length=1, max_length=TITLE_MAX)
    statement: str = Field(min_length=1, max_length=TEXT_MAX)
    rationale: str | None = Field(default=None, max_length=TEXT_MAX)
    status: SettableStatus = "accepted"
    decided_on: date | None = None
    needs_implementation: bool = True
    deciders: list[DeciderIn] = Field(default_factory=list, max_length=MAX_DECIDERS)
    source: str | None = Field(default=None, max_length=REF_MAX)


class PassageDecisionCreate(DecisionCreate, SelectionIn):
    """``POST /projects/{key}/meetings/{n}/decisions/``: the source is a selection of the meeting's passages.

    The selection is an ``excerpt_id`` of the meeting or ``parts``
    (``specivo.schemas.excerpt``); ``source`` must be left out.
    """

    @model_validator(mode="after")
    def _no_source(self) -> PassageDecisionCreate:
        if self.source is not None:
            raise ValueError("The source is the selection; leave source out")
        return self


class DecisionUpdate(_Fields):
    """``PATCH /projects/{key}/decisions/{n}/``: only the fields sent change; ``lock_version`` is required.

    ``null`` clears ``rationale``, ``decided_on`` and ``source``; ``deciders``
    replaces the deciders the writer may see (those hidden from them stay).
    ``status`` cannot become ``superseded`` here (use
    ``supersede``); setting another status on a superseded decision clears
    ``superseded_by``.
    """

    lock_version: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1, max_length=TITLE_MAX)
    statement: str | None = Field(default=None, min_length=1, max_length=TEXT_MAX)
    rationale: str | None = Field(default=None, max_length=TEXT_MAX)
    status: SettableStatus | None = None
    decided_on: date | None = None
    needs_implementation: bool | None = None
    deciders: list[DeciderIn] | None = Field(default=None, max_length=MAX_DECIDERS)
    source: str | None = Field(default=None, max_length=REF_MAX)

    @model_validator(mode="after")
    def _not_cleared(self) -> DecisionUpdate:
        for name in ("title", "statement", "status", "needs_implementation", "deciders"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


class DecisionSupersede(BaseModel):
    """``POST /projects/{key}/decisions/{n}/supersede/``: decision ``n`` is superseded by decision ``by``."""

    model_config = ConfigDict(extra="forbid")

    by: int = Field(gt=0, description="The number of the decision that supersedes this one (same project)")
    lock_version: int | None = Field(
        default=None, ge=0, description="This decision's lock_version as you read it; omitted: not checked"
    )


class DecisionLinkCreate(BaseModel):
    """``POST /projects/{key}/decisions/{n}/links/``."""

    model_config = ConfigDict(extra="forbid")

    link_type: LinkType
    target: str = Field(
        min_length=1,
        max_length=REF_MAX,
        description="implemented_by: an issue (ACME-20); documented_in: a wiki page (wiki:ACME/slug); relates: either",
    )


class DeciderOut(BaseModel):
    """A decider: ``login`` and ``display_name`` of a user, or a free-text ``name``.

    ``hidden`` is a user the reader may not see in the user directory: shown
    with no login and no name.
    """

    login: str | None = None
    display_name: str | None = None
    name: str | None = None
    hidden: bool = False


class SourceOut(BaseModel):
    """Where a decision was taken, shown only to a reader who may open it.

    A ``passage`` source is an excerpt of a meeting's transcript (one or more parts): ``ref`` is
    ``meeting:ACME/4#p20`` (its first passage), ``title`` the meeting's, ``at`` that passage's time in the
    recording (``00:14:10``) when it has one; ``parts`` lists all of it.
    """

    type: Literal["issue", "comment", "wiki_page", "meeting", "passage"]
    ref: str
    title: str
    url: str | None = None
    passage_number: int | None = None
    start_ms: int | None = None
    at: str | None = None
    #: Of a ``passage`` source: the excerpt and its parts (``ref``, ``passage_number`` and ``at`` are its first).
    excerpt_id: int | None = None
    parts: list[ExcerptPartOut] | None = None


class DecisionLinkOut(BaseModel):
    """One link of a decision to an issue or a page the reader may see."""

    id: int
    link_type: LinkType
    target: str = Field(description="The target's ref: ACME-20 or wiki:ACME/slug")
    target_type: Literal["issue", "wiki_page"]
    title: str
    status: str | None = None
    url: str | None = None
    at: datetime
    provenance: dict[str, Any]


class DecisionLinkTargetOut(BaseModel):
    """An issue or a wiki page the decision link form can take (``link-targets``)."""

    key: str = Field(description="The ref a link takes: ACME-20 or wiki:ACME/slug")
    subject: str = Field(description="The issue's subject or the page's title")
    type: Literal["issue", "wiki_page"]


class DecisionOut(BaseModel):
    """A decision as one reader may see it.

    ``source`` is null when there is none or the reader may not open it (the
    two look the same); links to items the reader may not see are left out.
    ``recorded_by`` is the login of whoever recorded it, ``agent`` the agent's
    client and key, ``on_behalf_of`` the person an agent acted for (or
    ``unknown``) and ``autonomous`` true for an agent that works for nobody;
    ``recorded`` says it in words. People are not named to an anonymous reader,
    and a user the reader's user directory hides is ``a person``.
    """

    ref: str
    project_key: str
    number: int
    title: str
    statement: str
    rationale: str | None
    status: DecisionStatus
    decided_on: date | None
    needs_implementation: bool
    deciders: list[DeciderOut]
    source: SourceOut | None
    supersedes: list[int]
    superseded_by: int | None
    links: list[DecisionLinkOut]
    recorded_by: str | None = None
    agent: dict[str, str] | None = None
    on_behalf_of: str | None = None
    autonomous: bool = False
    recorded: str | None = None
    provenance: dict[str, Any]
    lock_version: int
    created_at: datetime
    updated_at: datetime
