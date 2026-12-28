"""Pydantic schemas for repository integration endpoints."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationInfo, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from specivo.core.constants import MAX_DB_INT
from specivo.hooks.development import EnvironmentType
from specivo.hooks.repo_url import is_ssh_address
from specivo.schemas.common import PaginatedResponse

Provider = Literal["github", "gitlab", "gitea", "forgejo"]
Scope = Literal["project", "project_and_subprojects"]

# ``owner/repo``; GitLab nests groups, so any number of ``/`` segments.
_REPO_FULL_NAME = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")


def _validate_repo_full_name(v: str) -> str:
    v = v.strip().strip("/")
    if len(v) > 255 or not _REPO_FULL_NAME.fullmatch(v) or any(part in (".", "..") for part in v.split("/")):
        raise ValueError("repo_full_name must look like owner/repository")
    return v


def _validate_repo_url(v: str) -> str:
    v = v.strip()
    if len(v) > 2048:
        raise ValueError("repo_url must be 2048 characters or fewer")
    if is_ssh_address(v):
        # Converted to the repository's web URL when the integration is saved.
        return v
    parsed = urlparse(v)
    # Shown as a link in the UI: only web URLs, never javascript: or data:.
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("repo_url must be an http or https URL")
    return v


#: Which forge field a rule may read, and which Specivo field it may set from it.
MIRROR_RULE_TARGETS: dict[str, tuple[str, ...]] = {
    "label": ("tracker", "priority", "tag"),
    "type": ("tracker",),
    "state": ("status",),
    "assignee": ("assignee",),
    "priority": ("priority",),
}
#: The values of a ``state`` rule: closed for one of GitHub's reasons, or opened again.
MIRROR_STATES = ("completed", "not_planned", "duplicate", "reopened")

ForgeName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class IssueMirrorRule(BaseModel):
    """When the forge issue has *value* in *source*, the Specivo issue gets *target_id* in *target*.

    ``source`` is ``label``, ``type``, ``state`` (``completed``,
    ``not_planned``, ``duplicate`` or ``reopened``), ``assignee`` (a login) or
    ``priority`` (a value of the Priority field). A label sets the tracker,
    the priority or a tag; the others the field they stand for. Names are
    compared without regard to case. ``target_id`` is the id of what the rule sets.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal["label", "type", "state", "assignee", "priority"]
    value: ForgeName
    target: Literal["tracker", "priority", "tag", "status", "assignee"]
    target_id: int = Field(gt=0, le=MAX_DB_INT)

    @field_validator("value")
    @classmethod
    def _known_state(cls, value: str, info: ValidationInfo) -> str:
        if not value.isprintable():
            raise ValueError("a name cannot hold control characters")
        if info.data.get("source") == "state" and value not in MIRROR_STATES:
            raise ValueError("a state is one of: " + ", ".join(MIRROR_STATES))
        return value

    @field_validator("target")
    @classmethod
    def _target_fits(cls, target: str, info: ValidationInfo) -> str:
        source = info.data.get("source")
        if source is not None and target not in MIRROR_RULE_TARGETS[source]:
            raise ValueError(f"a {source} cannot set the {target}")
        return target


class IssueMirrorFilters(BaseModel):
    """Which forge issues get a Specivo issue; one that has it already is followed whatever they say.

    - ``with_labels``: only issues with at least one of these labels; empty for all.
    - ``without_labels``: never issues with one of these labels.
    - ``skip_bots``: not issues opened by a bot.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    with_labels: list[ForgeName] = Field(default_factory=list, max_length=20)
    without_labels: list[ForgeName] = Field(default_factory=list, max_length=20)
    skip_bots: bool = False

    @field_validator("with_labels", "without_labels")
    @classmethod
    def _printable(cls, value: list[str]) -> list[str]:
        if not all(name.isprintable() for name in value):
            raise ValueError("a name cannot hold control characters")
        return value


class IssueMirrorSettings(BaseModel):
    """Mirror the repository's new issues into the project (GitHub only, for now).

    - ``tracker_id``: the tracker new issues get; required while ``enabled``.
    - ``assignee_id``: the default assignee, someone ``$git`` may assign.
    - ``private``: create the issues private. A value other than the
      tracker's ``private_by_default`` needs the saver's ``set_issues_private``.
    - ``notify_user_ids``: up to 20 people told about each new issue, who
      also become its watchers.
    - ``comments``: copy new comments on mirrored issues; on by default. Off,
      later edits and deletions of comments copied before still count.
    - ``rules``: up to 100 (:class:`IssueMirrorRule`), in order: the first
      that matches wins for each field it sets; a type wins over a label for
      the tracker, the Priority field over a label for the priority. Every
      matching tag is added. Without a match the field gets its default.
    - ``milestones``: give the issue the project's open version with the name
      of its milestone; versions are never created.
    - ``filters``: which issues are mirrored (:class:`IssueMirrorFilters`).

    Rules count for new issues and later changes on the forge; saving them
    changes no issue mirrored before.

    Sending the block replaces it whole; there is no merge inside it.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1] = 1
    enabled: bool = False
    tracker_id: int | None = Field(default=None, gt=0, le=MAX_DB_INT, validate_default=True)
    assignee_id: int | None = Field(default=None, gt=0, le=MAX_DB_INT)
    private: bool = False
    notify_user_ids: list[Annotated[int, Field(gt=0, le=MAX_DB_INT)]] = Field(default_factory=list, max_length=20)
    comments: bool = True
    rules: list[IssueMirrorRule] = Field(default_factory=list, max_length=100)
    milestones: bool = False
    filters: IssueMirrorFilters = Field(default_factory=IssueMirrorFilters)

    @field_validator("notify_user_ids")
    @classmethod
    def _unique_people(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("notify_user_ids lists a person more than once")
        return value

    @field_validator("tracker_id")
    @classmethod
    def _tracker_when_enabled(cls, value: int | None, info: ValidationInfo) -> int | None:
        if value is None and info.data.get("enabled") is True:
            raise ValueError("tracker_id is required while mirroring is enabled")
        return value


class RepositorySettings(BaseModel):
    """What the repository may change on issues; everything is off by default.

    - ``commands_enabled``: commit messages may move issues (``Fixes KEY-1``
      on the default branch, to ``fixing_status_id``) as the commit's matched
      user. ``time_logging_enabled`` also lets ``KEY-1 @2h`` log time.
    - ``merge_automation_enabled``: a merged pull request with a closing
      reference moves the issue to ``merge_status_id``, as ``$git``.

    ``ignore_external_pull_requests`` is the exception: on by default, it
    skips pull request events from forks and from authors who are not
    collaborators, except the merge itself.

    ``issue_mirror`` (:class:`IssueMirrorSettings`) mirrors new forge issues
    into the project.

    ``environment_types`` maps deployment environment names to a type
    (``development``, ``testing``, ``staging``, ``production``), overriding
    the guess from the name. Names match without regard to case; a name
    ending in ``*`` matches every environment that starts with the rest
    (``review/*``). At most 100 entries.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    commands_enabled: bool = False
    time_logging_enabled: bool = False
    fixing_status_id: int | None = Field(default=None, gt=0)
    merge_status_id: int | None = Field(default=None, gt=0)
    merge_automation_enabled: bool = False
    ignore_external_pull_requests: bool = True
    environment_types: dict[str, EnvironmentType] = Field(default_factory=dict)
    # None until it is first saved. A PATCH that leaves it out keeps the stored block.
    issue_mirror: IssueMirrorSettings | None = None

    @field_validator("environment_types")
    @classmethod
    def _check_environment_types(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 100:
            raise ValueError("environment_types holds at most 100 entries")
        cleaned: dict[str, str] = {}
        for name, env_type in value.items():
            name = name.strip()
            if not name or len(name) > 255 or name == "*":
                raise ValueError("environment names must be 1 to 255 characters (and not just '*')")
            if name.lower() in {k.lower() for k in cleaned}:
                raise ValueError(f"environment {name!r} is listed twice")
            cleaned[name] = env_type
        return cleaned

    @model_validator(mode="after")
    def _check_dependencies(self) -> RepositorySettings:
        if self.time_logging_enabled and not self.commands_enabled:
            raise ValueError("time_logging_enabled needs commands_enabled")
        if self.merge_automation_enabled and self.merge_status_id is None:
            raise ValueError("merge_automation_enabled needs merge_status_id")
        return self


class RepositoryIntegrationCreate(BaseModel):
    """A new integration. The secret is always generated and returned once.

    ``repo_url`` may be a web URL or an SSH address; it is stored as the
    repository's web URL. Provider, URL and repository must agree (see
    ``specivo.hooks.repo_url``), else 422 naming the field at fault.
    """

    provider: Provider
    repo_full_name: str
    repo_url: str
    scope: Scope = "project"
    settings: RepositorySettings = Field(default_factory=RepositorySettings)
    # The project role $git gets for merge automation; the Automation role when omitted.
    automation_role_id: int | None = Field(default=None, gt=0)

    _check_name = field_validator("repo_full_name")(_validate_repo_full_name)
    _check_url = field_validator("repo_url")(_validate_repo_url)


class RepositoryIntegrationUpdate(BaseModel):
    """Partial update.

    Changing ``provider`` moves the integration to another forge: its hook URL
    changes (the old one answers 404 at once) and a new secret is generated
    and returned once. Provider, URL and repository are checked together
    whenever one of them is sent.
    """

    provider: Provider | None = None
    repo_full_name: str | None = None
    repo_url: str | None = None
    scope: Scope | None = None
    settings: RepositorySettings | None = None
    is_active: bool | None = None
    # The project role $git gets for merge automation; its current role (or Automation) when omitted.
    automation_role_id: int | None = Field(default=None, gt=0)
    # ``settings_version`` as last read: 409 ``repository_settings_changed`` when settings, address or scope
    # changed since.
    settings_version: str | None = Field(default=None, max_length=64)
    # ``reported_repo_name`` as last read, to take it over: 409 ``repository_name_changed`` when it is another now.
    # It gives the name and the URL, whatever else is sent for them.
    confirm_reported_name: str | None = Field(default=None, max_length=255)

    @field_validator("repo_full_name")
    @classmethod
    def validate_repo_full_name(cls, v: str | None) -> str | None:
        return None if v is None else _validate_repo_full_name(v)

    @field_validator("repo_url")
    @classmethod
    def validate_repo_url(cls, v: str | None) -> str | None:
        return None if v is None else _validate_repo_url(v)


class IssueMirrorLastIssueOut(BaseModel):
    """The latest issue the repository mirrored."""

    key: str
    created_at: datetime


class IssueMirrorFailureOut(BaseModel):
    """The latest failed ``issues`` delivery: when, and its delivery-log code (never payload text)."""

    at: datetime
    reason: str


class IssueMirrorTryIn(BaseModel):
    """A mirrored issue to try rules on: its ``number`` on the forge.

    ``issue_mirror``: a block that is not saved yet; without it the stored one is tried.
    """

    model_config = ConfigDict(extra="forbid")

    number: int = Field(gt=0, le=MAX_DB_INT)
    issue_mirror: IssueMirrorSettings | None = None


class IssueMirrorTryRuleOut(BaseModel):
    """One rule of the block, by its place in it.

    ``matches`` is null when Specivo has not seen that field of the forge
    issue yet. ``applies``: the rule decides its field; one that matches
    without applying comes after another, or its target cannot be used
    (``problem``, a code as in the errors of a save).
    """

    index: int
    matches: bool | None
    applies: bool
    problem: str | None = None


class IssueMirrorTryValueOut(BaseModel):
    """What a new issue like this one would get in ``field``: ``value`` (an id), by the rule ``rule`` or the default.

    ``status`` is only listed when a rule sets it: else a new issue starts in
    its tracker's default status. ``allowed`` is false when the workflow does
    not let ``$git`` give the mirrored issue itself this value now.
    ``name`` is only given for a version, which no rule names.
    """

    field: Literal["tracker", "priority", "status", "assignee", "version"]
    value: int | None
    rule: int | None = None
    allowed: bool = True
    name: str | None = None


class IssueMirrorTryOut(BaseModel):
    """What the rules make of a mirrored issue. Nothing is changed.

    ``unknown`` names the forge fields Specivo has not seen yet: of an issue
    mirrored before this version, until its next change. ``unsure`` names what
    could come out differently because of that (``tracker``, ``priority``,
    ``status``, ``assignee``, ``version``, ``tag``): its value in ``values`` or
    ``tag_ids`` is a guess. ``filtered`` is why
    the filters would leave the issue out (``bot``, ``label_missing``,
    ``label_excluded``, ``labels_unknown``), null when they let it in.
    """

    issue_key: str
    ref: str
    unknown: list[str]
    unsure: list[str]
    filtered: str | None
    rules: list[IssueMirrorTryRuleOut]
    values: list[IssueMirrorTryValueOut]
    tag_ids: list[int]


class IssueMirrorStatusOut(BaseModel):
    """How mirroring of one repository is doing.

    ``waiting`` counts ``issues`` deliveries not processed yet (the hourly
    limit, a retry); ``dropped`` those dropped for a full backlog in the last
    30 days.
    """

    last_issue: IssueMirrorLastIssueOut | None = None
    last_failure: IssueMirrorFailureOut | None = None
    waiting: int = 0
    dropped: int = 0


class RepositoryIntegrationOut(BaseModel):
    """An integration. ``hook_url`` is where the forge sends its webhooks.

    ``issue_mirror_status`` is None for providers whose issues are not
    mirrored. ``repository_private`` says whether the latest verified delivery
    showed the repository to be private (None before the first one).
    ``reported_repo_name`` is set while the forge calls the repository by a new
    name nobody confirmed: an update with it as ``confirm_reported_name``
    confirms the rename.
    ``settings_version`` changes with ``settings``, the address and ``scope``: sent back with an update,
    it keeps the update from overwriting what someone else saved meanwhile.
    """

    model_config = {"from_attributes": True}

    id: int
    public_id: uuid.UUID
    project_id: int
    provider: str
    repo_full_name: str
    reported_repo_name: str | None = None
    reported_repo_url: str | None = None
    repo_url: str
    default_branch: str
    scope: str
    settings: RepositorySettings
    settings_version: str
    is_active: bool
    last_delivery_at: datetime | None
    hook_url: str
    # The project role $git holds, shown while merge automation or issue mirroring is on.
    automation_role_id: int | None = None
    issue_mirror_status: IssueMirrorStatusOut | None = None
    repository_private: bool | None = None
    # Whether there is a key for replaying open issues; the key itself is shown once, when it is made.
    has_replay_key: bool = False
    created_at: datetime
    updated_at: datetime


class IssueReplayKeyOut(BaseModel):
    """A new replay key in clear, returned this once, with the hook URL it is used on."""

    replay_key: str
    hook_url: str


class RepositoryIntegrationSecretOut(RepositoryIntegrationOut):
    """An integration with its secret in clear: returned only by create and rotate-secret."""

    secret: str


class RepositoryIntegrationUpdateOut(RepositoryIntegrationOut):
    """An updated integration; ``secret`` is set, once, only when the provider changed."""

    secret: str | None = None


class RepositoryDeliveryOut(BaseModel):
    """One webhook delivery received for an integration, with the provider it came from."""

    model_config = {"from_attributes": True}

    id: int
    delivery_id: str
    provider: str
    event: str
    status: str
    detail: str | None
    received_at: datetime
    processed_at: datetime | None
    # A fixed code for the outcome (``hourly_limit``, ``backlog_full``, ``temporary_error``, ...).
    reason: str | None = None
    # Tries the sweeper claimed, and when a waiting (accepted) row is due again.
    attempts: int = 0
    next_attempt_at: datetime | None = None


class DevelopmentCommitOut(BaseModel):
    """A commit linked to an issue. The author email is never shown: it is not authenticated.

    ``id`` names the commit for detaching or moving it.
    """

    id: int | None = None
    sha: str
    short_sha: str
    first_line: str
    url: str
    branch: str | None
    author_name: str
    committed_at: datetime | None
    repository: str
    provider: str
    # The forge's page for ``branch``, for the issue page only: kept out of
    # the API and MCP output, which carry branch links in ``branches``.
    branch_url: SkipJsonSchema[str | None] = Field(default=None, exclude=True)


class DevelopmentPullRequestOut(BaseModel):
    """A pull/merge request linked to an issue; ``closing`` when it says it fixes the issue.

    ``id`` names the request for detaching or moving it.
    """

    id: int | None = None
    number: int
    title: str
    url: str
    state: str
    source_branch: str | None
    target_branch: str | None
    author_login: str | None
    merged_at: datetime | None
    closing: bool
    repository: str
    provider: str


class DevelopmentBranchOut(BaseModel):
    """A branch an issue was worked on: a linked commit's or pull request's, other than the default branch."""

    name: str
    url: str | None
    repository: str
    provider: str


class DevelopmentReviewOut(BaseModel):
    """One reviewer's latest verdict on a linked pull/merge request."""

    pull_request_id: int
    pull_request_number: int
    reviewer_login: str
    state: str
    submitted_at: datetime
    url: str
    repository: str
    provider: str


class DevelopmentCiRunOut(BaseModel):
    """A CI run, job or check of the issue's commits, pull requests or branches."""

    id: int
    run_type: str
    name: str
    status: str
    head_sha: str | None
    branch: str | None
    pull_request_number: int | None
    url: str
    attempt: int
    started_at: datetime | None
    completed_at: datetime | None
    occurred_at: datetime
    repository: str
    provider: str


class DevelopmentDeploymentOut(BaseModel):
    """A deployment of the issue's commits or branches; ``environment_type`` is None when unclassified."""

    id: int
    environment: str
    environment_type: str | None
    status: str
    sha: str | None
    ref: str | None
    url: str
    deployed_at: datetime | None
    occurred_at: datetime
    repository: str
    provider: str


class DevelopmentReleaseOut(BaseModel):
    """A tag or release the issue was released in, and the project version of the same name if there is one.

    ``source`` says why: ``tag_commit`` (the tag points at a linked commit),
    ``tag_push`` (the push that created the tag carried one) or
    ``default_branch`` (it reached the default branch before the tagged commit).
    """

    id: int
    tag_name: str
    name: str
    is_release: bool
    sha: str | None
    url: str
    released_at: datetime | None
    occurred_at: datetime
    source: str
    version_id: int | None
    version_name: str | None
    repository: str
    provider: str


class DevelopmentEnvironmentOut(BaseModel):
    """The latest successful deployment to one environment type (None: unclassified environments)."""

    environment_type: str | None
    environment: str
    deployed_at: datetime
    url: str
    repository: str
    provider: str


class DevelopmentRepositoryOut(BaseModel):
    """A repository the issue has activity in, with its link on the forge."""

    name: str
    url: str
    provider: str


class DevelopmentSummaryOut(BaseModel):
    """Counts and one combined status per kind.

    - ``pull_requests``: ``open`` if any is open (or draft), else ``merged``, else ``closed``;
    - ``reviews``: ``changes_requested`` if any reviewer asks for changes, else ``approved``, else ``commented``;
    - ``ci``: ``failing`` if the latest run of any check or workflow failed, else ``running``,
      else ``passing``, else ``neutral``;
    - each is None when there is nothing of that kind.
    """

    counts: dict[str, int]
    pull_requests: str | None = None
    reviews: str | None = None
    ci: str | None = None
    deployments: list[DevelopmentEnvironmentOut] = Field(default_factory=list)
    released_in: list[DevelopmentReleaseOut] = Field(default_factory=list)
    repositories: list[DevelopmentRepositoryOut] = Field(default_factory=list)


class DevelopmentTimelineItemOut(BaseModel):
    """One entry of an issue's development timeline.

    ``kind`` is ``commit``, ``pull_request``, ``review``, ``ci``,
    ``deployment`` or ``release``; ``id`` is the item's id within its kind.
    ``title`` is the commit's first line, the request's title, the run's
    name, the environment, or the tag; ``state`` the status of the kind.
    """

    kind: str
    id: int
    occurred_at: datetime
    title: str
    state: str | None = None
    url: str = ""
    repository: str
    provider: str
    sha: str | None = None
    branch: str | None = None
    number: int | None = None
    actor: str | None = None


DEVELOPMENT_KINDS = ("commit", "pull_request", "review", "ci", "deployment", "release")
DevelopmentKind = Literal["commit", "pull_request", "review", "ci", "deployment", "release"]


class IssueDevelopmentOut(BaseModel):
    """The development activity of an issue. ``commits`` holds the newest; ``commit_count`` all of them.

    ``summary`` gives counts and combined statuses; ``timeline`` everything in
    one list, newest first, filtered and paged by the request's ``kinds``,
    ``offset`` and ``limit``.
    """

    commit_count: int
    commits: list[DevelopmentCommitOut]
    pull_requests: list[DevelopmentPullRequestOut]
    branches: list[DevelopmentBranchOut]
    reviews: list[DevelopmentReviewOut] = Field(default_factory=list)
    ci_runs: list[DevelopmentCiRunOut] = Field(default_factory=list)
    deployments: list[DevelopmentDeploymentOut] = Field(default_factory=list)
    releases: list[DevelopmentReleaseOut] = Field(default_factory=list)
    summary: DevelopmentSummaryOut | None = None
    timeline: PaginatedResponse[DevelopmentTimelineItemOut] | None = None


class MoveDevelopmentItemIn(BaseModel):
    """Where to move a commit or pull request: another issue, by its key."""

    target_issue_ref: str = Field(min_length=3, max_length=50)
