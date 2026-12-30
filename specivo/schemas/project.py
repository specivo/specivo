"""Pydantic schemas for Project, Member, and Module endpoints."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.core.constants import (
    CONCEPT_EXTRACTION_MAX_RUN_LIMIT,
    CONCEPT_MAX_CONFIDENCE_THRESHOLD,
    CONCEPT_MIN_CONFIDENCE_THRESHOLD,
    CONVERSATION_RETENTION_MAX_DAYS,
    GRAPH_METADATA_KEY_MAX_LENGTH,
    GRAPH_METADATA_KEYS_MAX,
    MEETING_MEDIA_RETENTION_MAX_DAYS,
    SIMILAR_LINKS_DEFAULT_THRESHOLD,
    SIMILAR_LINKS_MAX_THRESHOLD,
    SIMILAR_LINKS_MIN_THRESHOLD,
)
from specivo.schemas.knowledge_health import KnowledgeHealthConfig
from specivo.schemas.speech_jobs import SpeechProjectSettings
from specivo.schemas.working_hours import WorkingHours
from specivo.services.branch_name import (
    DEFAULT_BRANCH_FORMAT,
    DEFAULT_BRANCH_TYPE,
    DEFAULT_BRANCH_TYPES,
    validate_branch_format,
)

# ---------------------------------------------------------------------------
# Project schemas
# ---------------------------------------------------------------------------

_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9-]{0,98}[a-z0-9]$|^[a-z]$")
_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,127}$")


_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


class ProjectCreate(BaseModel):
    name: str
    identifier: str
    key: str
    description: str | None = None
    parent_key: str | None = None
    is_public: bool = False
    color: str | None = None
    modules: list[str] | None = None
    # Per-project derived (computed) metadata, settable at creation time so a
    # project never has to ship unconfigured pending a follow-up PATCH. Same
    # semantics as ``ProjectUpdate.computed_metadata``.
    computed_metadata: dict | None = None

    @field_validator("color")
    @classmethod
    def validate_color(cls, v: str | None) -> str | None:
        if v is not None and not _HEX_COLOR_RE.match(v):
            raise ValueError("color must be a valid hex color (e.g. #c49a3c)")
        return v

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        v = v.strip().lower()
        if not re.match(r"^[a-z][a-z0-9-]*[a-z0-9]$|^[a-z]$", v):
            raise ValueError(
                "identifier must be lowercase, start with a letter, and contain only letters, digits, and hyphens"
            )
        if len(v) > 100:
            raise ValueError("identifier must be 100 characters or fewer")
        return v

    @field_validator("key")
    @classmethod
    def validate_key(cls, v: str) -> str:
        v = v.strip().upper()
        if not _KEY_RE.match(v):
            raise ValueError(
                "key must be 2–128 uppercase characters, start with a letter, and contain only letters and digits"
            )
        return v

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be empty")
        if len(v) > 255:
            raise ValueError("name must be 255 characters or fewer")
        return v


_BRANCH_TYPE_RE = re.compile(r"[A-Za-z0-9._-]{1,30}")


class BranchNameConfig(BaseModel):
    """How the "Copy branch name" button builds a branch name (see ``specivo.services.branch_name``).

    ``format`` must contain ``{key}`` and may use ``{type}`` and ``{slug}``;
    ``types`` maps tracker names (compared case-insensitively) to the
    ``{type}`` value, and ``default_type`` covers every other tracker.
    """

    model_config = ConfigDict(extra="forbid")

    format: str = DEFAULT_BRANCH_FORMAT
    types: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_BRANCH_TYPES), max_length=50)
    default_type: str = DEFAULT_BRANCH_TYPE

    @field_validator("format")
    @classmethod
    def _check_format(cls, v: str) -> str:
        return validate_branch_format(v.strip())

    @field_validator("types")
    @classmethod
    def _check_types(cls, v: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for tracker, branch_type in v.items():
            name = tracker.strip().lower()
            if not name or len(name) > 255:
                raise ValueError("Tracker names must be 1 to 255 characters")
            if not _BRANCH_TYPE_RE.fullmatch(branch_type):
                raise ValueError("A type may only hold letters, digits, '.', '_' and '-' (at most 30)")
            out[name] = branch_type
        return out

    @field_validator("default_type")
    @classmethod
    def _check_default_type(cls, v: str) -> str:
        if not _BRANCH_TYPE_RE.fullmatch(v):
            raise ValueError("A type may only hold letters, digits, '.', '_' and '-' (at most 30)")
        return v


class ProjectUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    is_public: bool | None = None
    status: int | None = None
    color: str | None = None
    # Per-project derived (computed) metadata: a {key: value} map. Each key is
    # auto-filled on every issue in this project (server-side, all clients) and
    # is never stored on the issue, so it cannot drift. See
    # ``specivo.services.computed_metadata_service``.
    computed_metadata: dict | None = None
    # The "Copy branch name" format and tracker types; replaces the stored one.
    branch_name: BranchNameConfig | None = None
    # Suggest similar issues on the new issue form (on unless set to false).
    similar_issues: bool | None = None
    typed_link_hints: bool | None = None
    # Store search impressions (result refs, ranks and scores of searches) for this project's items:
    # true or false; an explicit null follows the visibility (a private project stores none, a public
    # one stores). Left out: unchanged.
    search_impressions: bool | None = None
    reply_by_email: bool | None = Field(
        default=None,
        description="Allow replies to issue notification mail. Explicit null restores the instance default.",
    )
    # Requests: client messages of the project's chats that wait for staff (conversation_request_settings).
    conversation_request_rule: Literal["every_client_message", "marked_only"] | None = Field(
        default=None,
        description=(
            "Which messages of chats become requests: every_client_message (what a client writes waits for an "
            "answer; the default) or marked_only (only those somebody marks)."
        ),
    )
    request_requires_issue: bool | None = Field(
        default=None, description="An answered request still needs an issue. Off when never set."
    )
    requests_on_calendar: bool | None = Field(
        default=None, description="Show request deadlines to the people responsible. On when never set."
    )
    staff_reaction_answers: bool | None = Field(
        default=None, description="A staff reaction to a client's message counts as an answer. Off when never set."
    )
    request_gap_hours: float | None = Field(
        default=None,
        ge=0.25,
        le=240,
        description="Working hours until a request without an answer is overdue. 4 when never set.",
    )
    request_issue_gap_hours: float | None = Field(
        default=None,
        ge=0.25,
        le=240,
        description="Working hours until a request without an issue is overdue, where one is needed. "
        "24 when never set.",
    )
    conversation_suggestions_auto: bool | None = Field(
        default=None,
        description=(
            "Ask the project's AI provider after new chat messages which of them look like a request or need no "
            "reply; a person accepts each suggestion. Off when never set. Needs a provider and a person signed in; "
            "the AI usage is logged in the name of whoever switched it on."
        ),
    )
    working_hours: WorkingHours | None = Field(
        default=None, description="When the project's staff work; replaces the whole object."
    )
    # The knowledge health rule parameters; replaces the stored object (what it leaves out takes the defaults).
    knowledge_health: KnowledgeHealthConfig | None = Field(
        default=None,
        description=(
            "Parameters of the knowledge health rules: stale_page.grace_days (1), resolved_without_docs.trackers "
            "(['Feature']) and .closed_within_days (90), decision_without_issue.older_than_days (14). Replaces the "
            "stored object; what it leaves out takes the defaults."
        ),
    )
    # Whether meeting recordings may go to the speech service; replaces the stored object (manage_project).
    speech: SpeechProjectSettings | None = Field(
        default=None,
        description=(
            "Meeting recordings and the speech service: enabled (false), allow_remote_vendors (false), "
            "auto_transcribe (false), language ('auto', a code, or two codes), diarization ('preferred' or 'off'), "
            "playback_copy ('keep_original' or 'replace_original'). Replaces the stored object; what it leaves out "
            "takes the defaults."
        ),
    )
    # Issue metadata keys whose values become link graph nodes; replaces the stored list.
    graph_metadata_keys: list[str] | None = Field(
        default=None,
        description=(
            "Issue metadata keys whose string values become link graph nodes (component:KEY/<value>, "
            f"metadata:KEY/<key>/<value>). At most {GRAPH_METADATA_KEYS_MAX} keys, each without '/'. "
            "An empty list turns them all off."
        ),
    )
    # Centred cosine similarity a suggested link needs in this project.
    similar_links_threshold: float | None = Field(
        default=None,
        ge=SIMILAR_LINKS_MIN_THRESHOLD,
        le=SIMILAR_LINKS_MAX_THRESHOLD,
        description=(
            "How much closer two issues or wiki pages must be than two typical items of the project to be "
            "suggested as related (kind similar in the link graph): their cosine similarity once the project's "
            f"mean document vector is taken off both, from {SIMILAR_LINKS_MIN_THRESHOLD} to "
            f"{SIMILAR_LINKS_MAX_THRESHOLD}; {SIMILAR_LINKS_DEFAULT_THRESHOLD} when never set. Higher means fewer, "
            "stronger suggestions. Applies from the next computation of the project's suggestions."
        ),
    )
    similar_links_cross_project: bool | None = None
    similar_links_method: Literal["auto", "keyword", "embedding", "off"] | None = None
    similar_links_keyword_threshold: float | None = Field(default=None, ge=0.05, le=0.9)
    # Concept extraction with the project's AI provider (off unless switched on).
    concept_extraction: bool | None = Field(
        default=None,
        description=(
            "Extract concepts (features, external systems, decisions, terms) from the project's issues and wiki "
            "pages with the project's AI provider, as concept nodes of the link graph. Switching it on needs a "
            "provider (PUT /projects/{key}/ai-provider/, instance administrators); the AI usage is logged in the "
            "name of whoever switched it on."
        ),
    )
    concept_confidence_threshold: float | None = Field(
        default=None,
        ge=CONCEPT_MIN_CONFIDENCE_THRESHOLD,
        le=CONCEPT_MAX_CONFIDENCE_THRESHOLD,
        description=(
            "The confidence a concept mention needs to be shown by default; below it, it is a suggestion "
            "(include_suggestions=true). 0.6 when never set."
        ),
    )
    concept_extraction_run_limit: int | None = Field(
        default=None,
        ge=1,
        le=CONCEPT_EXTRACTION_MAX_RUN_LIMIT,
        description="How many changed issues and pages one extraction run sends to the provider. 50 when never set.",
    )
    ai_agent_confirm: bool | None = Field(
        default=None,
        description=(
            "Let agents (API keys, MCP) confirm links a rule or a model made; their confirmation is shown as "
            "agent_confirmed, never as a person's. Off when never set. Only a person signed in may switch it on: "
            "through an API key it is 403 api_key_not_allowed."
        ),
    )
    graph_people_edges: list[str] | None = Field(
        default=None,
        description=(
            "People edges the link graph shows, from issues and wiki pages to the people who worked on them: "
            "author (authored), commenter (commented), wiki_editor (edited), time_logger (logged_time); "
            "meeting_speaker (spoke_in, from a meeting) and conversation_speaker (wrote_in, from a chat) likewise. "
            "Replaces the stored list; an empty list turns them off, the default. Only a person signed in may add "
            "a value: through an API key it is 403 api_key_not_allowed."
        ),
    )
    meeting_media_retention_days: int | None = Field(
        default=None,
        ge=0,
        le=MEETING_MEDIA_RETENTION_MAX_DAYS,
        description=(
            "Days after a meeting was held (its end, else its start) that its uploaded recording is deleted, "
            "once a day; the transcript stays. 0 keeps recordings, the default."
        ),
    )
    conversation_retention_days: int | None = Field(
        default=None,
        ge=1,
        le=CONVERSATION_RETENTION_MAX_DAYS,
        description=(
            "Days the project's chats keep their messages, when shorter than the instance keeps them (422 for more); "
            "older ones are deleted for good once a day. Explicit null follows the instance. Meetings are not affected."
        ),
    )
    # Currency the project's money reports use. Only applied when present in
    # the payload: a code sets the override (it must be an enabled currency),
    # null or "" clears it so the instance reporting currency applies.
    reporting_currency_code: str | None = None
    # Who pays for AI usage on the project when no billing account decides:
    # employer, employee or none. Changing it re-resolves the project's
    # entries whose payer came from it.
    ai_usage_payer_default: Literal["employer", "employee", "none"] | None = Field(
        default=None,
        description=(
            "Who pays for AI usage logged on this project when no billing account decides: "
            "employer, employee or none (unknown)."
        ),
    )
    # parent_id: use model_fields_set to detect whether this field was provided.
    # - Not in payload          → not in model_fields_set  → do not change parent
    # - parent_id=null in JSON  → in model_fields_set, value is None  → move to root
    # - parent_id=<int>         → in model_fields_set, value is int   → reparent
    parent_id: int | None = None

    @field_validator("color")
    @classmethod
    def validate_color(cls, v: str | None) -> str | None:
        if v is not None and not _HEX_COLOR_RE.match(v):
            raise ValueError("color must be a valid hex color (e.g. #c49a3c)")
        return v

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("name must not be empty")
            if len(v) > 255:
                raise ValueError("name must be 255 characters or fewer")
        return v

    @field_validator("reporting_currency_code")
    @classmethod
    def validate_reporting_currency_code(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().upper()
        if not v:
            return None
        if not re.fullmatch(r"[A-Z]{3}", v):
            raise ValueError("reporting_currency_code must be a three-letter ISO 4217 code")
        return v

    @field_validator("graph_metadata_keys")
    @classmethod
    def validate_graph_metadata_keys(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        keys = list(dict.fromkeys(k.strip() for k in v if k.strip()))
        if len(keys) > GRAPH_METADATA_KEYS_MAX:
            raise ValueError(f"graph_metadata_keys takes at most {GRAPH_METADATA_KEYS_MAX} keys")
        for key in keys:
            if "/" in key:
                raise ValueError(f"A graph metadata key cannot contain '/': {key!r}")
            if len(key) > GRAPH_METADATA_KEY_MAX_LENGTH:
                raise ValueError(f"A graph metadata key is at most {GRAPH_METADATA_KEY_MAX_LENGTH} characters")
        return keys

    @field_validator("graph_people_edges")
    @classmethod
    def validate_graph_people_edges(cls, v: list[str] | None) -> list[str] | None:
        from specivo.services.entity_link_people import PEOPLE_EDGE_VALUES

        if v is None:
            return None
        values = {value.strip() for value in v}
        unknown = sorted(values - set(PEOPLE_EDGE_VALUES))
        if unknown:
            raise ValueError(
                f"Unknown graph_people_edges value(s): {', '.join(unknown)}; use {', '.join(PEOPLE_EDGE_VALUES)}"
            )
        return [value for value in PEOPLE_EDGE_VALUES if value in values]

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: int | None) -> int | None:
        if v is not None and v not in (1, 5, 9):
            raise ValueError("status must be 1 (active), 5 (closed), or 9 (archived)")
        return v


class ProjectOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    name: str
    identifier: str
    key: str
    description: str | None
    parent_id: int | None
    parent_key: str | None = None
    is_public: bool
    status: int
    color: str | None = None
    # Undisclosed (``None``) for an anonymous visitor, populated for everyone
    # else — the same "not disclosed" state ``computed_metadata`` documents
    # below. ``path`` and ``parent_key`` name ancestor projects, which may be
    # private even when this one is public; ``issue_sequence`` counts every
    # issue ever created here, including the private ones a visitor cannot
    # see; and ``inherit_members`` describes a membership model an anonymous
    # visitor has no part in. None of the four is filled with a stand-in
    # value, because a wrong number is worse than an absent one.
    path: str | None = None
    inherit_members: bool | None = None
    issue_sequence: int | None = None
    created_at: datetime
    updated_at: datetime
    # Per-project derived (computed) metadata, echoed back so a configured
    # project is distinguishable from an unconfigured one.
    #
    # Only populated for callers who may manage the project; everyone else
    # gets ``None``. The three states are therefore distinct:
    #   None  -> not disclosed (no manage permission, or a list response)
    #   {}    -> visible and empty (nothing configured)
    #   {...} -> visible and configured
    #
    # List responses always leave this ``None``: resolving the permission
    # per project would cost one role lookup per row (see
    # ``permission_service.get_user_roles``, cached per (user, project)).
    # Read it from the single-project endpoint instead.
    computed_metadata: dict | None = None
    # The "Copy branch name" settings in effect (defaults when none are
    # stored). Like ``computed_metadata``, left ``None`` in list responses.
    branch_name: BranchNameConfig | None = None
    # Whether the project suggests similar issues on the new issue form (the
    # instance switch can still turn it off). ``None`` in list responses.
    similar_issues: bool | None = None
    typed_link_hints: bool | None = None
    # Detail only: the project's own search impressions choice (true, false, or null: follow the
    # visibility) and whether its items' impressions are stored (off for a private project, on for a
    # public one, unless the choice says otherwise).
    search_impressions: bool | None = None
    search_impressions_effective: bool | None = None
    # Detail only: the knowledge health rule parameters in effect (defaults filled in).
    knowledge_health: KnowledgeHealthConfig | None = None
    # Detail only: the speech service settings in effect (defaults filled in).
    speech: SpeechProjectSettings | None = None
    # The issue metadata keys that become link graph nodes (default ["component"]). ``None`` in list responses.
    graph_metadata_keys: list[str] | None = None
    # Detail only: the centred cosine similarity a suggested link needs in the project.
    similar_links_threshold: float | None = None
    similar_links_cross_project: bool | None = None
    similar_links_method: Literal["auto", "keyword", "embedding", "off"] | None = None
    similar_links_keyword_threshold: float | None = None
    # Detail only: concept extraction switch, confidence threshold and run limit.
    concept_extraction: bool | None = None
    concept_confidence_threshold: float | None = None
    concept_extraction_run_limit: int | None = None
    # Detail only: whether agents may confirm links a rule or a model made.
    ai_agent_confirm: bool | None = None
    # Detail only: the people edges the link graph shows (default none).
    graph_people_edges: list[str] | None = None
    # Detail only: days after which meeting recordings are deleted (0 keeps them).
    meeting_media_retention_days: int | None = None
    # Null follows the instance.
    conversation_retention_days: int | None = None
    # The project's own reporting currency; ``None`` means it follows the
    # instance setting. Left ``None`` for anonymous visitors.
    reporting_currency_code: str | None = None
    # The reporting currency in effect (the override, else the instance
    # setting). ``None`` in list responses and for anonymous visitors.
    reporting_currency: str | None = None
    # Who pays for AI usage when no billing account decides (employer,
    # employee or none). ``None`` in list responses and for anonymous visitors.
    ai_usage_payer_default: str | None = None
    # Detail only: the rules for requests in chats, in effect.
    conversation_request_rule: str | None = None
    request_requires_issue: bool | None = None
    requests_on_calendar: bool | None = None
    staff_reaction_answers: bool | None = None
    request_gap_hours: float | None = None
    request_issue_gap_hours: float | None = None
    conversation_suggestions_auto: bool | None = None
    working_hours: WorkingHours | None = None
    # Detail only. Null follows the instance default.
    reply_by_email: bool | None = None


# ---------------------------------------------------------------------------
# Anonymous access schemas (admin-only)
# ---------------------------------------------------------------------------

# Kept out of ProjectCreate/ProjectUpdate/ProjectOut on purpose: only instance
# administrators read or change what anonymous visitors may see.
AnonymousPermission = Literal["view_issues", "view_wiki"]


class ProjectAnonymousPermissionsUpdate(BaseModel):
    anonymous_permissions: list[AnonymousPermission]


class ProjectAnonymousPermissionsOut(BaseModel):
    key: str
    is_public: bool
    anonymous_permissions: list[str]


# ---------------------------------------------------------------------------
# Rename schemas (admin-only)
# ---------------------------------------------------------------------------


class ProjectRenameRequest(BaseModel):
    new_key: str | None = None
    new_identifier: str | None = None
    reason: str | None = None

    @field_validator("new_key")
    @classmethod
    def validate_new_key(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip().upper()
            if not _KEY_RE.match(v):
                raise ValueError("new_key must be 2-128 uppercase chars, start with a letter")
        return v

    @field_validator("new_identifier")
    @classmethod
    def validate_new_identifier(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip().lower()
            if not _IDENTIFIER_RE.match(v):
                raise ValueError("new_identifier must be lowercase, start with a letter, letters/digits/hyphens only")
            if len(v) > 100:
                raise ValueError("new_identifier must be 100 characters or fewer")
        return v

    @model_validator(mode="after")
    def at_least_one_field(self) -> ProjectRenameRequest:
        if self.new_key is None and self.new_identifier is None:
            raise ValueError("At least one of new_key or new_identifier must be provided")
        return self


class ProjectRenameOut(ProjectOut):
    old_key: str | None = None
    old_identifier: str | None = None
    issues_rekeyed: int = 0


# ---------------------------------------------------------------------------
# Member schemas
# ---------------------------------------------------------------------------


class MemberAdd(BaseModel):
    """Request body for adding a principal to a project.

    A membership is held by a user or by a user group, never both and never
    neither, so exactly one of ``user_id`` / ``group_id`` must be supplied.
    """

    user_id: int | None = None
    group_id: int | None = None
    role_ids: list[int]

    @model_validator(mode="after")
    def check_principal(self) -> MemberAdd:
        if self.user_id is not None and self.group_id is not None:
            raise ValueError("Provide either user_id or group_id, not both")
        if self.user_id is None and self.group_id is None:
            raise ValueError("Provide either user_id or group_id")
        return self

    @model_validator(mode="after")
    def check_role_ids(self) -> MemberAdd:
        if not self.role_ids:
            raise ValueError("role_ids must contain at least one role")
        return self


class MemberUpdateRoles(BaseModel):
    role_ids: list[int]

    @model_validator(mode="after")
    def check_role_ids(self) -> MemberUpdateRoles:
        if not self.role_ids:
            raise ValueError("role_ids must contain at least one role")
        return self


class AssigneeSuggestionOut(BaseModel):
    """A person issues of a project can be assigned to, for filter and picker suggestions."""

    id: int
    login: str
    display_name: str
    avatar_url: str | None = None
    avatar_color: str = ""
    is_service_account: bool = False


class MemberOut(BaseModel):
    """One project membership row, held by a user or by a user group.

    This is one flat shape with a ``principal_type`` discriminator rather than
    a union of two schemas.  The two kinds share everything that matters to a
    client — the roles, and the fact that this is a membership on this
    project — and differ only in how the holder is named, so a union would
    duplicate the common half and force every consumer to branch before
    reading it.  The fields belonging to the other kind are simply ``None``:
    a user row has no ``group_id``/``name``/``user_count``, and a group row
    has no ``user_id``/``login``/``display_name``.
    """

    model_config = {"from_attributes": True}

    principal_type: Literal["user", "group"]
    roles: list[str]
    role_ids: list[int] = []

    # Set on user rows only.
    user_id: int | None = None
    login: str | None = None
    display_name: str | None = None

    # Set on group rows only.
    group_id: int | None = None
    name: str | None = None
    user_count: int | None = None


# ---------------------------------------------------------------------------
# Module schemas
# ---------------------------------------------------------------------------

KNOWN_MODULES = frozenset({"issue_tracking", "wiki", "time_tracking", "meetings", "conversations"})


class ModuleToggle(BaseModel):
    modules: dict[str, bool]

    @field_validator("modules")
    @classmethod
    def validate_modules(cls, v: dict[str, bool]) -> dict[str, bool]:
        unknown = set(v.keys()) - KNOWN_MODULES
        if unknown:
            raise ValueError(f"Unknown modules: {', '.join(sorted(unknown))}")
        return v


class ModulesOut(BaseModel):
    modules: dict[str, bool]
