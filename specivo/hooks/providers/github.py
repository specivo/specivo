"""GitHub, and the GitHub-shaped parser that Gitea and Forgejo share.

GitHub signs the raw body with HMAC-SHA256 and sends ``sha256=<hex>`` in
``X-Hub-Signature-256``; the event is in ``X-GitHub-Event`` and the delivery
id in ``X-GitHub-Delivery``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from specivo.hooks import development as dev
from specivo.hooks.development import CiRunEvent, DeploymentEvent, ReleaseEvent, ReviewEvent
from specivo.hooks.providers.base import (
    PR_BODY_MAX_LENGTH,
    PR_TITLE_MAX_LENGTH,
    ForgeIssueCommentEvent,
    ForgeIssueEvent,
    ForgeIssueRef,
    PullRequestEvent,
    PushEvent,
    SignatureError,
    branch_of,
    constant_time_equal,
    cut_text,
    delivery_id_from,
    dict_at,
    forge_id_or_none,
    header,
    hmac_sha256_hex,
    int_or_none,
    is_null_sha,
    list_at,
    parse_commits,
    repository_id,
    repository_private,
    sha_or_none,
    str_or_none,
    timestamp,
    web_url,
)
from specivo.hooks.repo_url import is_repo_full_name

#: GitHub's ``author_association`` values for people with a role in the repository.
_COLLABORATOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _login(user: dict[str, Any]) -> str | None:
    return str_or_none(user.get("login")) or str_or_none(user.get("username"))


def _is_bot(user: dict[str, Any]) -> bool:
    return user.get("type") == "Bot" or (_login(user) or "").endswith("[bot]")


def _repo_id(side: Any) -> int | None:
    """The repository id of a ``head`` or ``base``: Gitea and Forgejo send ``repo_id``, all send ``repo.id``."""
    if not isinstance(side, dict):
        return None
    return forge_id_or_none(side.get("repo_id")) or forge_id_or_none(dict_at(side, "repo").get("id"))


def _external(pr: dict[str, Any], *, needs_author_association: bool) -> bool:
    """From a fork, or by an author without a role, or the payload cannot show otherwise.

    The head and base repositories must both be named and be the same one;
    a missing id (a deleted fork sends ``head.repo: null``) counts as a fork.
    ``author_association`` is judged where present; only GitHub sends it, so
    only there does its absence make the request external.
    """
    head_id, base_id = _repo_id(pr.get("head")), _repo_id(pr.get("base"))
    if head_id is None or base_id is None or head_id != base_id:
        return True
    association = str_or_none(pr.get("author_association"))
    if association is None:
        return needs_author_association
    return association.upper() not in _COLLABORATOR_ASSOCIATIONS


class GitHubShapedPayloads:
    """Payload parsing for forges whose push and pull request payloads follow GitHub's.

    A pull request is merged when ``merged`` is true, or when it is closed
    with a ``merged_at``; closed otherwise; open, or draft with ``draft``.
    """

    #: Whether the forge always sends ``author_association`` (GitHub does; Gitea and Forgejo never do).
    sends_author_association = False

    def repo_full_name(self, payload: dict[str, Any]) -> str | None:
        return str_or_none(dict_at(payload, "repository").get("full_name"))

    def parse_push(self, payload: dict[str, Any]) -> PushEvent:
        ref = str_or_none(payload.get("ref")) or ""
        pusher = dict_at(payload, "pusher")
        sender = dict_at(payload, "sender")
        return PushEvent(
            repo_full_name=self.repo_full_name(payload),
            ref=ref,
            branch=branch_of(ref),
            default_branch=str_or_none(dict_at(payload, "repository").get("default_branch")),
            commits=parse_commits(payload.get("commits")),
            # GitHub's pusher has ``name``; Gitea and Forgejo send ``login``/``username``.
            pusher_login=str_or_none(pusher.get("login"))
            or str_or_none(pusher.get("username"))
            or str_or_none(sender.get("login"))
            or str_or_none(pusher.get("name")),
            after=None
            if payload.get("deleted") is True or is_null_sha(payload.get("after"))
            else sha_or_none(payload.get("after")),
            deleted=payload.get("deleted") is True or is_null_sha(payload.get("after")),
        )

    def parse_pull_request(self, payload: dict[str, Any]) -> PullRequestEvent | None:
        pr = dict_at(payload, "pull_request")
        number = int_or_none(pr.get("number")) or int_or_none(payload.get("number"))
        if number is None:
            return None
        merged_at = timestamp(pr.get("merged_at"))
        if pr.get("merged") is True or (pr.get("state") == "closed" and merged_at is not None):
            state = "merged"
        elif pr.get("state") == "closed":
            state = "closed"
        else:
            state = "draft" if pr.get("draft") is True else "open"
        return PullRequestEvent(
            repo_full_name=self.repo_full_name(payload),
            number=number,
            title=(str_or_none(pr.get("title")) or "")[:PR_TITLE_MAX_LENGTH],
            body=(str_or_none(pr.get("body")) or "")[:PR_BODY_MAX_LENGTH],
            url=str_or_none(pr.get("html_url")) or "",
            state=state,
            source_branch=str_or_none(dict_at(pr, "head").get("ref")),
            target_branch=str_or_none(dict_at(pr, "base").get("ref")),
            default_branch=str_or_none(dict_at(payload, "repository").get("default_branch")),
            author_login=_login(dict_at(pr, "user")),
            merged_by_login=_login(dict_at(pr, "merged_by")) if state == "merged" else None,
            merged_at=merged_at if state == "merged" else None,
            merge_commit_sha=sha_or_none(pr.get("merge_commit_sha")) if state == "merged" else None,
            updated_at=timestamp(pr.get("updated_at")),
            action=str_or_none(payload.get("action")),
            external=_external(pr, needs_author_association=self.sends_author_association),
        )

    # -- events beyond push and pull request ---------------------------------

    _KINDS = {
        "push": dev.KIND_PUSH,
        "pull_request": dev.KIND_PULL_REQUEST,
        "pull_request_review": dev.KIND_REVIEW,
        "check_run": dev.KIND_CI,
        "check_suite": dev.KIND_CI,
        "workflow_run": dev.KIND_CI,
        "workflow_job": dev.KIND_CI,
        "deployment": dev.KIND_DEPLOYMENT,
        "deployment_status": dev.KIND_DEPLOYMENT,
        "create": dev.KIND_RELEASE,
        "release": dev.KIND_RELEASE,
    }

    def event_kind(self, event: str) -> str | None:
        return self._KINDS.get(event)

    def parse_issue(self, payload: dict[str, Any]) -> ForgeIssueEvent | None:  # noqa: ARG002
        """Gitea and Forgejo issues are not mirrored (yet); GitHub overrides this."""
        return None

    def parse_issue_comment(self, payload: dict[str, Any]) -> ForgeIssueCommentEvent | None:  # noqa: ARG002
        """Gitea and Forgejo issues are not mirrored (yet); GitHub overrides this."""
        return None

    def parse_ci(self, event: str, payload: dict[str, Any]) -> CiRunEvent | None:
        obj = dict_at(payload, event)
        external_id = forge_id_or_none(obj.get("id"))
        if event not in ("check_run", "check_suite", "workflow_run", "workflow_job") or external_id is None:
            return None
        suite = dict_at(obj, "check_suite")
        if event == "check_suite":
            name = str_or_none(dict_at(obj, "app").get("name")) or "Check suite"
        elif event == "workflow_job":
            name = str_or_none(obj.get("name")) or "Job"
            workflow = str_or_none(obj.get("workflow_name"))
            name = f"{workflow} / {name}" if workflow else name
        else:
            name = str_or_none(obj.get("name")) or event.replace("_", " ")
        started = timestamp(obj.get("started_at")) or timestamp(obj.get("run_started_at"))
        completed = timestamp(obj.get("completed_at"))
        updated = timestamp(obj.get("updated_at"))
        numbers = tuple(
            n
            for item in list_at(obj, "pull_requests")
            if isinstance(item, dict) and (n := int_or_none(item.get("number"))) is not None
        )
        return CiRunEvent(
            run_type=event,
            external_id=external_id,
            name=name[:255],
            status=dev.ci_status(str_or_none(obj.get("status")), str_or_none(obj.get("conclusion"))),
            head_sha=sha_or_none(obj.get("head_sha")),
            branch=cut_text(str_or_none(obj.get("head_branch")) or str_or_none(suite.get("head_branch")), 255) or None,
            pull_request_numbers=numbers[:20],
            url=web_url(obj.get("html_url")) or web_url(obj.get("details_url")),
            attempt=int_or_none(obj.get("run_attempt")) or 1,
            started_at=started,
            completed_at=completed,
            updated_at=dev.latest_time(updated, completed, started, timestamp(obj.get("created_at"))),
        )

    def parse_deployment(self, event: str, payload: dict[str, Any]) -> DeploymentEvent | None:
        deployment = dict_at(payload, "deployment")
        external_id = forge_id_or_none(deployment.get("id"))
        if external_id is None:
            return None
        status_obj = dict_at(payload, "deployment_status")
        if event == "deployment_status" and status_obj:
            status = dev.deployment_status(str_or_none(status_obj.get("state")))
            updated = dev.latest_time(timestamp(status_obj.get("updated_at")), timestamp(status_obj.get("created_at")))
            url = (
                web_url(status_obj.get("environment_url"))
                or web_url(status_obj.get("log_url"))
                or web_url(status_obj.get("target_url"))
            )
        else:
            status = dev.CI_PENDING
            updated = dev.latest_time(timestamp(deployment.get("updated_at")), timestamp(deployment.get("created_at")))
            url = ""
        environment = (
            str_or_none(status_obj.get("environment"))
            or str_or_none(deployment.get("environment"))
            or str_or_none(deployment.get("original_environment"))
        )
        if environment is None:
            return None
        return DeploymentEvent(
            external_id=external_id,
            environment=environment[:255],
            status=status,
            sha=sha_or_none(deployment.get("sha")),
            ref=cut_text(deployment.get("ref"), 255) or None,
            url=url,
            updated_at=updated,
        )

    def parse_release(self, event: str, payload: dict[str, Any]) -> ReleaseEvent | None:
        if event == "create":
            # A new branch is not a release; a tag is (GitHub sends no SHA here, Gitea and Forgejo do).
            tag = str_or_none(payload.get("ref"))
            if payload.get("ref_type") != "tag" or tag is None:
                return None
            return ReleaseEvent(
                tag_name=tag.removeprefix("refs/tags/")[:255],
                name="",
                sha=sha_or_none(payload.get("sha")),
                url="",
                released_at=None,
                is_release=False,
            )
        if event != "release":
            return None
        release = dict_at(payload, "release")
        tag = str_or_none(release.get("tag_name"))
        if tag is None:
            return None
        action = str_or_none(payload.get("action")) or ""
        deleted = action in ("deleted", "unpublished")
        published = release.get("draft") is not True and not deleted
        commitish = sha_or_none(release.get("target_commitish"))
        return ReleaseEvent(
            tag_name=tag[:255],
            name=cut_text(release.get("name"), 255),
            sha=commitish,
            url=web_url(release.get("html_url")),
            released_at=timestamp(release.get("published_at")) or timestamp(release.get("created_at")),
            is_release=published,
            release_deleted=deleted,
        )

    _GITEA_REVIEW_EVENTS = {
        "pull_request_review_approved": dev.REVIEW_APPROVED,
        "pull_request_review_rejected": dev.REVIEW_CHANGES_REQUESTED,
        "pull_request_review_comment": dev.REVIEW_COMMENTED,
        "pull_request_approved": dev.REVIEW_APPROVED,
        "pull_request_rejected": dev.REVIEW_CHANGES_REQUESTED,
        "pull_request_comment": dev.REVIEW_COMMENTED,
    }

    def parse_reviews(self, event: str, payload: dict[str, Any]) -> list[ReviewEvent]:
        pr = dict_at(payload, "pull_request")
        number = int_or_none(pr.get("number")) or int_or_none(payload.get("number"))
        if number is None:
            return []
        if event in self._GITEA_REVIEW_EVENTS:
            # Gitea and Forgejo: the event names the verdict, the sender is the reviewer.
            reviewer = _login(dict_at(payload, "sender"))
            if reviewer is None:
                return []
            return [
                ReviewEvent(
                    number=number,
                    reviewer_login=reviewer[:255],
                    state=self._GITEA_REVIEW_EVENTS[event],
                    submitted_at=timestamp(pr.get("updated_at")),
                    url=web_url(pr.get("html_url")),
                )
            ]
        if event != "pull_request_review":
            return []
        review = dict_at(payload, "review")
        reviewer = _login(dict_at(review, "user"))
        state = (str_or_none(review.get("state")) or "").lower()
        if payload.get("action") == "dismissed":
            state = dev.REVIEW_DISMISSED
        if reviewer is None or state not in dev.REVIEW_STATES:
            return []
        return [
            ReviewEvent(
                number=number,
                reviewer_login=reviewer[:255],
                state=state,
                submitted_at=timestamp(review.get("submitted_at")),
                url=web_url(review.get("html_url")),
            )
        ]


#: The longest title and body read from an issue payload; the mirror cuts them further.
_ISSUE_TITLE_MAX_LENGTH = 1024
_ISSUE_BODY_MAX_LENGTH = 1024 * 1024
#: ``mirrored_issues.external_id`` and ``external_repo_id`` hold this many characters.
_FORGE_ID_MAX_LENGTH = 64


#: At most this many labels and assignees of an issue are read (GitHub allows 100 and 10), cut at this length.
_ISSUE_NAMES_MAX = 100
_ISSUE_NAME_MAX_LENGTH = 256
_PRIORITY_FIELD = "priority"
#: Where an event about one label, type, milestone or assignee names it, next to the issue.
_CHANGED = {
    "labeled": ("label", "name"),
    "unlabeled": ("label", "name"),
    "typed": ("type", "name"),
    "untyped": ("type", "name"),
    "milestoned": ("milestone", "title"),
    "demilestoned": ("milestone", "title"),
    "assigned": ("assignee", "login"),
    "unassigned": ("assignee", "login"),
}


def _names(issue: dict[str, Any], key: str, name_key: str) -> tuple[str, ...] | None:
    """The names in the list *key* of an issue; None when the payload has no such list."""
    items = issue.get(key)
    if not isinstance(items, list):
        return None
    names = (str_or_none(item.get(name_key)) for item in items[:_ISSUE_NAMES_MAX] if isinstance(item, dict))
    return tuple(name[:_ISSUE_NAME_MAX_LENGTH] for name in names if name)


def _name_of(issue: dict[str, Any], key: str, name_key: str) -> str | None:
    """The name of the object *key* of an issue: empty when it is null, None when the payload has no such key."""
    if key not in issue:
        return None
    if issue[key] is None:
        return ""
    return cut_text(dict_at(issue, key).get(name_key), _ISSUE_NAME_MAX_LENGTH) or None


def _changed_name(payload: dict[str, Any], action: str) -> str | None:
    """The name an event about one label, type, milestone or assignee adds or takes away; None when it has none."""
    if action not in _CHANGED:
        return None
    key, name_key = _CHANGED[action]
    return _name_of(payload, key, name_key) or None


def _field_text(value: dict[str, Any], option_key: str) -> str | None:
    """The name of the chosen option of an issue field, else its text; None for anything else."""
    name = str_or_none(dict_at(value, option_key).get("name")) or str_or_none(value.get("value"))
    return name[:_ISSUE_NAME_MAX_LENGTH] if name else None


def _priority(payload: dict[str, Any], issue: dict[str, Any]) -> str | None:
    """The value of the issue field Priority: empty without one, None when the payload does not say.

    ``field_added`` and ``field_removed`` name the one field they are about
    next to the issue; the issue's own list of values may be missing.
    """
    changed = str_or_none(dict_at(payload, "issue_field").get("name")) or ""
    if changed.strip().lower() == _PRIORITY_FIELD:
        if payload.get("action") == "field_removed":
            return ""
        if payload.get("action") == "field_added":
            return _field_text(dict_at(payload, "issue_field_value"), "option")
    values = issue.get("issue_field_values")
    if not isinstance(values, list):
        return None
    for value in values[:_ISSUE_NAMES_MAX]:
        name = str_or_none(value.get("issue_field_name")) if isinstance(value, dict) else None
        if name is not None and name.strip().lower() == _PRIORITY_FIELD:
            return _field_text(value, "single_select_option")
    return ""


def _text_before(changes: dict[str, Any], field: str, limit: int) -> str | None:
    """``changes.<field>.from`` of an edit; None when the edit did not change *field*."""
    if not isinstance(changes.get(field), dict):
        return None
    return cut_text(changes[field].get("from"), limit)


def _issue_ref(changes: dict[str, Any], which: str) -> ForgeIssueRef | None:
    """The *which* (``new`` or ``old``) issue and repository of a transfer; None unless both are named."""
    issue, repo = dict_at(changes, f"{which}_issue"), dict_at(changes, f"{which}_repository")
    external_id, number = forge_id_or_none(issue.get("id")), int_or_none(issue.get("number"))
    if external_id is None or number is None or not repo or len(str(external_id)) > _FORGE_ID_MAX_LENGTH:
        return None
    name = str_or_none(repo.get("full_name"))
    repo_id = repository_id({"repository": repo})
    return ForgeIssueRef(
        external_id=str(external_id),
        number=number,
        repo_full_name=name if name is not None and is_repo_full_name(name) else None,
        repo_id=repo_id if repo_id is None or len(repo_id) <= _FORGE_ID_MAX_LENGTH else None,
        repo_private=repository_private({"repository": repo}),
    )


class GitHubProvider(GitHubShapedPayloads):
    name = "github"
    sends_author_association = True

    _KINDS = {**GitHubShapedPayloads._KINDS, "issues": dev.KIND_ISSUE, "issue_comment": dev.KIND_ISSUE_COMMENT}

    def parse_issue(self, payload: dict[str, Any]) -> ForgeIssueEvent | None:
        """An ``issues`` event: the action, the issue and the repository; None unless the shape is an issue's.

        The payload must name an action, the issue's id and number, and must
        not be about a pull request (GitHub sends those as pull request events,
        but a crafted body could claim otherwise). The signature does not cover
        the event's name, so a body with a ``comment`` is not read as a change
        to the issue whatever name it came under.
        """
        return None if "comment" in payload else self._issue(payload)

    def parse_issue_comment(self, payload: dict[str, Any]) -> ForgeIssueCommentEvent | None:
        """An ``issue_comment`` event; None unless it names a comment and the issue it is on (:meth:`parse_issue`)."""
        comment = dict_at(payload, "comment")
        external_id = forge_id_or_none(comment.get("id"))
        issue = self._issue(payload)
        if issue is None or external_id is None or len(str(external_id)) > _FORGE_ID_MAX_LENGTH:
            return None
        user = dict_at(comment, "user")
        author_id = forge_id_or_none(user.get("id"))
        return ForgeIssueCommentEvent(
            action=issue.action,
            issue=issue,
            external_id=str(external_id),
            body=cut_text(comment.get("body"), _ISSUE_BODY_MAX_LENGTH),
            author_login=_login(user),
            author_is_bot=_is_bot(user),
            created_at=timestamp(comment.get("created_at")),
            updated_at=timestamp(comment.get("updated_at")),
            body_from=_text_before(dict_at(payload, "changes"), "body", _ISSUE_BODY_MAX_LENGTH),
            author_id=None if author_id is None else str(author_id)[:_FORGE_ID_MAX_LENGTH],
        )

    def _issue(self, payload: dict[str, Any]) -> ForgeIssueEvent | None:
        issue = dict_at(payload, "issue")
        action = str_or_none(payload.get("action"))
        external_id = forge_id_or_none(issue.get("id"))
        number = int_or_none(issue.get("number"))
        if action is None or external_id is None or number is None or "pull_request" in issue:
            return None
        user = dict_at(issue, "user")
        changes = dict_at(payload, "changes")
        return ForgeIssueEvent(
            action=action[:50],
            external_id=str(external_id),
            number=number,
            title=cut_text(issue.get("title"), _ISSUE_TITLE_MAX_LENGTH),
            body=cut_text(issue.get("body"), _ISSUE_BODY_MAX_LENGTH),
            html_url=web_url(issue.get("html_url")),
            reporter_login=_login(user),
            reporter_is_bot=_is_bot(user),
            reporter_association=str_or_none(issue.get("author_association")),
            state=str_or_none(issue.get("state")),
            updated_at=timestamp(issue.get("updated_at")),
            repo_full_name=self.repo_full_name(payload),
            repo_id=repository_id(payload),
            repo_private=repository_private(payload),
            created_at=timestamp(issue.get("created_at")),
            state_reason=str_or_none(issue.get("state_reason")),
            title_from=_text_before(changes, "title", _ISSUE_TITLE_MAX_LENGTH),
            body_from=_text_before(changes, "body", _ISSUE_BODY_MAX_LENGTH),
            moved_to=_issue_ref(changes, "new"),
            moved_from=_issue_ref(changes, "old"),
            labels=_names(issue, "labels", "name"),
            type_name=_name_of(issue, "type", "name"),
            milestone=_name_of(issue, "milestone", "title"),
            assignees=_names(issue, "assignees", "login"),
            priority=_priority(payload, issue),
            changed_name=_changed_name(payload, action),
        )

    def verify(self, headers: Mapping[str, str], raw_body: bytes, secret: str) -> None:
        given = header(headers, "X-Hub-Signature-256")
        if not given:
            raise SignatureError("missing X-Hub-Signature-256")
        if not constant_time_equal(given, "sha256=" + hmac_sha256_hex(secret, raw_body)):
            raise SignatureError("X-Hub-Signature-256 does not match")

    def event_type(self, headers: Mapping[str, str]) -> str | None:
        return (header(headers, "X-GitHub-Event") or "").strip().lower() or None

    def delivery_id(self, headers: Mapping[str, str], raw_body: bytes) -> str:
        return delivery_id_from(headers, ("X-GitHub-Delivery",), raw_body)
