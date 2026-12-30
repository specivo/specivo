"""Repository integration models: a project's connected forge repositories and what they send.

- ``RepositoryIntegration``: one repository connected to one project, with its
  own hook URL (``public_id``) and secret.
- ``RepositoryDelivery``: one webhook delivery received for an integration;
  unique per (integration, forge delivery id), which is what makes a
  redelivery harmless.
- ``RepositoryCommit``: a commit that referenced an issue; unique per
  (integration, sha).
- ``IssueCommitLink``: a commit linked to an issue; its primary key is what
  makes each (commit, issue) journal and command happen once.
- ``PullRequest``: a pull/merge request; unique per (integration, number).
- ``IssuePullRequestLink``: a pull request linked to an issue; its primary
  key makes each (pull request, issue) journal happen once.
- ``PullRequestReview``: one reviewer's latest verdict on a pull request.
- ``CiRun``: a CI run, job or check (GitHub checks and Actions, GitLab
  pipelines and jobs, Gitea/Forgejo Actions).
- ``Deployment``: a deployment to an environment and its latest status.
- ``RepositoryRelease``: a tag, and the release made from it if any.
- ``IssueReleaseLink``: an issue released in a tag ("Released in v1.2").
- ``DevelopmentDetachment``: a commit or pull request someone detached from
  an issue; links are never made again for that pair.

CI runs and deployments have no link table: they belong to an issue through
its linked commits and pull requests, worked out when read (see
``specivo.services.repository_activity``), so detaching or moving a commit
moves its builds and deployments with it.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin

PROVIDERS = ("github", "gitlab", "gitea", "forgejo")

SCOPE_PROJECT = "project"
SCOPE_PROJECT_AND_SUBPROJECTS = "project_and_subprojects"
SCOPES = (SCOPE_PROJECT, SCOPE_PROJECT_AND_SUBPROJECTS)

DELIVERY_ACCEPTED = "accepted"
DELIVERY_DUPLICATE = "duplicate"
DELIVERY_IGNORED = "ignored"
DELIVERY_PROCESSED = "processed"
DELIVERY_FAILED = "failed"
DELIVERY_STATUSES = (DELIVERY_ACCEPTED, DELIVERY_DUPLICATE, DELIVERY_IGNORED, DELIVERY_PROCESSED, DELIVERY_FAILED)

#: The forge event of an issue opened or changed (GitHub's name); its deliveries hold someone else's text.
ISSUES_EVENT = "issues"
#: A comment on an issue (GitHub's name).
ISSUE_COMMENT_EVENT = "issue_comment"
#: The deliveries that hold someone else's text: the payload goes as soon as the delivery is done.
MIRROR_EVENTS = (ISSUES_EVENT, ISSUE_COMMENT_EVENT)

#: ``manual``: moved to the issue by a person (``specivo.services.repository_activity``).
LINK_SOURCES = ("message", "branch", "manual")
LINK_KEYWORDS = ("refs", "fixes")

PR_OPEN = "open"
PR_DRAFT = "draft"
PR_MERGED = "merged"
PR_CLOSED = "closed"
PR_STATES = (PR_OPEN, PR_DRAFT, PR_MERGED, PR_CLOSED)
PR_LINK_SOURCES = ("title", "body", "branch", "manual")

CI_STATUSES = ("pending", "running", "success", "failure", "cancelled", "skipped", "neutral")
CI_RUN_TYPES = ("check_run", "check_suite", "workflow_run", "workflow_job", "pipeline", "job")
DEPLOYMENT_STATUSES = ("pending", "running", "success", "failure", "cancelled", "inactive")
REVIEW_STATES = ("approved", "changes_requested", "commented", "dismissed")
RELEASE_LINK_SOURCES = ("tag_commit", "tag_push", "default_branch")
DETACHED_ITEM_TYPES = ("commit", "pull_request")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


class RepositoryIntegration(Base, TimestampMixin):
    """A forge repository connected to a project.

    ``secret_encrypted`` is a ``secret_box`` token (purpose
    ``repo-integration-secret``), shown in clear only on create and rotate.
    ``scope`` decides which issues references may resolve to: the project's
    own, or also its subprojects'. ``settings`` holds the commit command
    switches (``commands_enabled``, ``time_logging_enabled``,
    ``fixing_status_id``, ``merge_status_id``, ``merge_automation_enabled``).
    """

    __tablename__ = "repository_integrations"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_repository_integrations_public_id"),
        CheckConstraint(_in("provider", PROVIDERS), name="ck_repository_integrations_provider"),
        CheckConstraint(_in("scope", SCOPES), name="ck_repository_integrations_scope"),
        # The same repository may be connected to several projects, once per project.
        Index(
            "uq_repository_integrations_project_provider_repo",
            "project_id",
            "provider",
            func.lower(text("repo_full_name")),
            unique=True,
        ),
        Index("ix_repository_integrations_created_by_id", "created_by_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, default=uuid.uuid4)
    # The unique expression index leads with project_id, so it also serves as the FK index.
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    repo_full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # What the forge calls the repository since a rename nobody confirmed; None
    # while that is ``repo_full_name``, which only a manager sets. For display
    # and the address of its issues: it gives no rights.
    reported_repo_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    repo_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    # A ``secret_box`` token (purpose ``repo-integration-replay-key``) of the key that
    # signs replayed new issues and nothing else (``issue_mirror.replay``); None without one.
    replay_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="main", server_default="main")
    scope: Mapped[str] = mapped_column(String(30), nullable=False, default=SCOPE_PROJECT, server_default=SCOPE_PROJECT)
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # The forge's id of the repository, as text: taken from the first verified
    # ``ping`` or ``issues`` delivery, then checked on every delivery that
    # names one. Cleared when the provider, repository or URL changes.
    external_repo_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ``repository.private`` of the latest verified delivery; None before the first one.
    external_repo_private: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # The forge's update time of the repository in the latest delivery that named
    # it by its current name: only a later delivery may report another one.
    external_repo_named_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When issue mirroring was last turned on, or the repository changed while it
    # was on: a change to an issue opened before that does not create it.
    issue_mirror_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def current_repo_name(self) -> str:
        """The name the repository has on the forge, as far as known; not a proof of anything."""
        return self.reported_repo_name or self.repo_full_name

    def __repr__(self) -> str:
        return f"<RepositoryIntegration id={self.id} provider={self.provider} repo={self.repo_full_name!r}>"


class RepositoryDelivery(Base):
    """One webhook delivery received for an integration.

    ``payload`` is kept for processing and the delivery log, without the
    per-commit file lists (and cleared once a delivery of the issue mirror is
    done; a deletion given up keeps the ids it names).
    ``provider`` is the forge that sent it: an integration's provider can
    change, and old rows keep theirs. Rows older than the retention period are
    pruned by the scheduled cleanup, except accepted ones still waiting.
    """

    __tablename__ = "repository_deliveries"
    __table_args__ = (
        UniqueConstraint("integration_id", "delivery_id", name="uq_repository_deliveries_integration_delivery"),
        CheckConstraint(_in("status", DELIVERY_STATUSES), name="ck_repository_deliveries_status"),
        CheckConstraint(_in("provider", PROVIDERS), name="ck_repository_deliveries_provider"),
        # The delivery log, newest first; also serves as the FK index.
        Index("ix_repository_deliveries_integration_received", "integration_id", text("received_at DESC")),
        # The sweeper claims accepted rows that are due (see repository_delivery_retry).
        Index(
            "ix_repository_deliveries_accepted_next_attempt",
            "next_attempt_at",
            postgresql_where=text("status = 'accepted'"),
        ),
        Index("ix_repository_deliveries_received_at", "received_at"),
        # Deletions that wait or were given up, by the forge issue they name (issue_mirror.deletions).
        Index(
            "ix_repository_deliveries_deletions",
            "integration_id",
            text("((payload -> 'issue') ->> 'id')"),
            postgresql_where=text("payload ->> 'action' = 'deleted'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    integration_id: Mapped[int] = mapped_column(
        ForeignKey("repository_integrations.id", ondelete="CASCADE"), nullable=False
    )
    delivery_id: Mapped[str] = mapped_column(String(100), nullable=False)
    # The provider the integration had when this arrived; it may have changed since.
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    event: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Tries the sweeper has claimed (the first, queued by the endpoint, is not counted).
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # When an accepted row is due again: after a lost task, a failed try, or the hourly window.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A fixed code for the outcome (``backlog_full``, ``temporary_error``, ...), never text from the payload.
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)

    def __repr__(self) -> str:
        return f"<RepositoryDelivery id={self.id} event={self.event!r} status={self.status}>"


class RepositoryCommit(Base):
    """A commit seen in a push that referenced at least one issue in scope.

    ``matched_user_id`` is the Specivo user whose *verified* email equals the
    commit author email; the author email itself is not authenticated.
    """

    __tablename__ = "repository_commits"
    __table_args__ = (
        # Leads with integration_id, so it also serves as the FK index.
        UniqueConstraint("integration_id", "sha", name="uq_repository_commits_integration_sha"),
        Index(
            "ix_repository_commits_matched_user_id",
            "matched_user_id",
            postgresql_where=text("matched_user_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    integration_id: Mapped[int] = mapped_column(
        ForeignKey("repository_integrations.id", ondelete="CASCADE"), nullable=False
    )
    sha: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    author_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    author_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    matched_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    @property
    def short_sha(self) -> str:
        return self.sha[:7]

    @property
    def first_line(self) -> str:
        return self.message.strip().split("\n", 1)[0].strip() if self.message else ""

    def __repr__(self) -> str:
        return f"<RepositoryCommit id={self.id} sha={self.sha[:12]}>"


class IssueCommitLink(Base):
    """A commit linked to an issue, from its message or its branch name."""

    __tablename__ = "issue_commit_links"
    __table_args__ = (
        CheckConstraint(_in("source", LINK_SOURCES), name="ck_issue_commit_links_source"),
        CheckConstraint(f"keyword IS NULL OR {_in('keyword', LINK_KEYWORDS)}", name="ck_issue_commit_links_keyword"),
        # The primary key leads with commit_id; issue_id needs its own index.
        Index("ix_issue_commit_links_issue_id", "issue_id"),
    )

    commit_id: Mapped[int] = mapped_column(ForeignKey("repository_commits.id", ondelete="CASCADE"), primary_key=True)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    keyword: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # When the message's ``Fixes`` command ran for this issue, whatever its
    # outcome: the first time Specivo saw the commit on the default branch.
    # NULL while a fixing link waits on another branch; never reset, so the
    # command runs at most once per (commit, issue).
    fix_ran_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __repr__(self) -> str:
        return f"<IssueCommitLink commit_id={self.commit_id} issue_id={self.issue_id} source={self.source}>"


class PullRequest(Base, TimestampMixin):
    """A pull request (GitHub, Gitea, Forgejo) or merge request (GitLab) that referenced an issue.

    ``provider_updated_at`` is the forge's update time of the version stored;
    an event carrying an older one is not applied, so events that arrive out
    of order never move the state backwards.
    """

    __tablename__ = "pull_requests"
    __table_args__ = (
        # Leads with integration_id, so it also serves as the FK index.
        UniqueConstraint("integration_id", "provider", "number", name="uq_pull_requests_integration_provider_number"),
        CheckConstraint(_in("state", PR_STATES), name="ck_pull_requests_state"),
        CheckConstraint(_in("provider", PROVIDERS), name="ck_pull_requests_provider"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    integration_id: Mapped[int] = mapped_column(
        ForeignKey("repository_integrations.id", ondelete="CASCADE"), nullable=False
    )
    # The forge the request lives on. Numbers are per forge, so a provider
    # change starts a new numbering and the old requests stay as they were.
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    source_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    target_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    author_login: Mapped[str | None] = mapped_column(String(255), nullable=True)
    merged_by_login: Mapped[str | None] = mapped_column(String(255), nullable=True)
    merged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    merge_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<PullRequest id={self.id} number={self.number} state={self.state}>"


class IssuePullRequestLink(Base):
    """A pull request linked to an issue, from its title, body or source branch.

    ``closing`` is true when the reference used a fixing keyword. Merge
    automation sets ``merge_handled_at`` when it has acted on the pair, so it
    acts once per issue per merge. A refused move is tried again by later
    deliveries, but ``merge_refused_at`` keeps it to one note on the issue.
    ``merge_qualified_at`` is set on the links that were closing when the
    pull request became merged: automation acts on those only, never on a
    reference or keyword added by editing the text after the merge.
    """

    __tablename__ = "issue_pull_request_links"
    __table_args__ = (
        CheckConstraint(_in("source", PR_LINK_SOURCES), name="ck_issue_pull_request_links_source"),
        # The primary key leads with pull_request_id; issue_id needs its own index.
        Index("ix_issue_pull_request_links_issue_id", "issue_id"),
    )

    pull_request_id: Mapped[int] = mapped_column(ForeignKey("pull_requests.id", ondelete="CASCADE"), primary_key=True)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    closing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    merge_handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    merge_refused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    merge_qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __repr__(self) -> str:
        return f"<IssuePullRequestLink pull_request_id={self.pull_request_id} issue_id={self.issue_id}>"


class PullRequestReview(Base):
    """One reviewer's latest verdict on a pull request; unique per (pull request, reviewer login)."""

    __tablename__ = "pull_request_reviews"
    __table_args__ = (
        UniqueConstraint("pull_request_id", "reviewer_login", name="uq_pull_request_reviews_pr_reviewer"),
        CheckConstraint(_in("state", REVIEW_STATES), name="ck_pull_request_reviews_state"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    pull_request_id: Mapped[int] = mapped_column(ForeignKey("pull_requests.id", ondelete="CASCADE"), nullable=False)
    reviewer_login: Mapped[str] = mapped_column(String(255), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    # The forge's time of the review; the time it was received when the forge sends none.
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    provider_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CiRun(Base, TimestampMixin):
    """A CI run, job or check, one row per forge object, holding its latest state.

    ``provider_updated_at``, ``attempt`` and ``status`` order the events (see
    ``specivo.hooks.development.ci_order_key``); ``occurred_at`` is when it
    last changed, by the forge's clock when it says.
    """

    __tablename__ = "ci_runs"
    __table_args__ = (
        UniqueConstraint(
            "integration_id", "provider", "run_type", "external_id", name="uq_ci_runs_integration_provider_type_id"
        ),
        CheckConstraint(_in("status", CI_STATUSES), name="ck_ci_runs_status"),
        CheckConstraint(_in("run_type", CI_RUN_TYPES), name="ck_ci_runs_run_type"),
        CheckConstraint(_in("provider", PROVIDERS), name="ck_ci_runs_provider"),
        Index("ix_ci_runs_integration_sha", "integration_id", "head_sha"),
        Index("ix_ci_runs_integration_branch", "integration_id", "branch"),
        Index("ix_ci_runs_integration_pr", "integration_id", "provider", "pull_request_number"),
        Index("ix_ci_runs_integration_occurred", "integration_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    integration_id: Mapped[int] = mapped_column(
        ForeignKey("repository_integrations.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    run_type: Mapped[str] = mapped_column(String(20), nullable=False)
    external_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    pull_request_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Deployment(Base, TimestampMixin):
    """A deployment to one environment, holding its latest status.

    ``deployed_at`` is set when a success status is applied and kept when the
    deployment later becomes ``inactive`` (replaced by a newer one).
    """

    __tablename__ = "deployments"
    __table_args__ = (
        UniqueConstraint("integration_id", "provider", "external_id", name="uq_deployments_integration_provider_id"),
        CheckConstraint(_in("status", DEPLOYMENT_STATUSES), name="ck_deployments_status"),
        CheckConstraint(_in("provider", PROVIDERS), name="ck_deployments_provider"),
        Index("ix_deployments_integration_sha", "integration_id", "sha"),
        Index("ix_deployments_integration_ref", "integration_id", "ref"),
        Index("ix_deployments_integration_occurred", "integration_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    integration_id: Mapped[int] = mapped_column(
        ForeignKey("repository_integrations.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    external_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    environment: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deployed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RepositoryRelease(Base, TimestampMixin):
    """A tag, unique per (integration, provider, tag name), and the release made from it.

    ``sha`` is the commit the tag points at, when a payload said so;
    ``is_release`` is true while a published release exists for the tag.
    """

    __tablename__ = "repository_releases"
    __table_args__ = (
        UniqueConstraint("integration_id", "provider", "tag_name", name="uq_repository_releases_integration_tag"),
        CheckConstraint(_in("provider", PROVIDERS), name="ck_repository_releases_provider"),
        Index("ix_repository_releases_integration_occurred", "integration_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    integration_id: Mapped[int] = mapped_column(
        ForeignKey("repository_integrations.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    tag_name: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    is_release: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class IssueReleaseLink(Base):
    """An issue released in a tag; ``version_id`` is the issue's project version of the same name, if any."""

    __tablename__ = "issue_release_links"
    __table_args__ = (
        CheckConstraint(_in("source", RELEASE_LINK_SOURCES), name="ck_issue_release_links_source"),
        Index("ix_issue_release_links_issue_id", "issue_id"),
        Index("ix_issue_release_links_version_id", "version_id"),
    )

    release_id: Mapped[int] = mapped_column(ForeignKey("repository_releases.id", ondelete="CASCADE"), primary_key=True)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    version_id: Mapped[int | None] = mapped_column(ForeignKey("versions.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class DevelopmentDetachment(Base):
    """A commit or pull request detached from an issue by a person; never linked to it again automatically."""

    __tablename__ = "development_detachments"
    __table_args__ = (
        UniqueConstraint("item_type", "item_id", "issue_id", name="uq_development_detachments_item_issue"),
        CheckConstraint(_in("item_type", DETACHED_ITEM_TYPES), name="ck_development_detachments_item_type"),
        Index("ix_development_detachments_issue_id", "issue_id"),
        Index("ix_development_detachments_detached_by_id", "detached_by_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    item_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # A repository_commits or pull_requests id; the row goes when the issue goes, and is pruned with the item.
    item_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=False)
    detached_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
