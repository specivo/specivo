"""Helpers for repository webhook tests: integrations, push payloads and signed requests."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration

FORGE_FIXTURES = Path(__file__).resolve().parent / "forge"
SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
REPO = "example-org/widgets"


def fixture_payload(name: str) -> dict[str, Any]:
    return json.loads((FORGE_FIXTURES / name).read_bytes())


async def make_integration(
    db: AsyncSession,
    project: Project,
    *,
    provider: str = "github",
    repo: str = REPO,
    secret: str = SECRET,
    scope: str = "project",
    is_active: bool = True,
    created_by_id: int | None = None,
    settings: dict[str, Any] | None = None,
    default_branch: str = "main",
) -> RepositoryIntegration:
    integration = RepositoryIntegration(
        project_id=project.id,
        provider=provider,
        repo_full_name=repo,
        repo_url=f"https://forge.example.com/{repo}",
        secret_encrypted=secret_box.encrypt(secret, "repo-integration-secret"),
        scope=scope,
        is_active=is_active,
        created_by_id=created_by_id,
        settings=settings or {},
        default_branch=default_branch,
    )
    db.add(integration)
    await db.commit()
    await db.refresh(integration)
    return integration


def commit(sha_seed: str, message: str, *, name: str = "Alex Example", email: str = "alex@example.com") -> dict:
    sha = hashlib.sha1(sha_seed.encode()).hexdigest()
    return {
        "id": sha,
        "message": message,
        "timestamp": "2026-10-30T10:00:00+07:00",
        "url": f"https://forge.example.com/{REPO}/commit/{sha}",
        "author": {"name": name, "email": email, "username": "alex-example"},
        "added": ["a.txt"],
        "removed": [],
        "modified": ["b.txt"],
    }


def push_payload(
    provider: str,
    commits: list[dict],
    *,
    branch: str = "main",
    repo: str = REPO,
    ref: str | None = None,
) -> dict[str, Any]:
    """A push payload in the provider's shape, built on its fixture."""
    name = {"github": "github_push.json", "gitlab": "gitlab_push.json"}.get(provider, f"{provider}_push.json")
    payload = copy.deepcopy(fixture_payload(name))
    payload["ref"] = ref or f"refs/heads/{branch}"
    payload["commits"] = commits
    if provider == "gitlab":
        payload["project"]["path_with_namespace"] = repo
    else:
        payload["repository"]["full_name"] = repo
        payload["head_commit"] = commits[-1] if commits else None
    return payload


def pull_request_payload(
    provider: str,
    *,
    number: int = 7,
    title: str = "Add the login form",
    body: str = "",
    branch: str = "feat/login-form",
    target: str = "main",
    state: str = "open",
    updated_at: str = "2026-10-02T15:30:00Z",
    author: str = "alex-example",
    merged_by: str = "sam-example",
    repo: str = REPO,
    external: bool = False,
    author_association: str | None = None,
) -> dict[str, Any]:
    """A pull/merge request payload in the provider's shape, built on its fixture.

    *state* is Specivo's (``open``, ``draft``, ``merged``, ``closed``).
    *external* opens it from a fork (another source repository or project);
    *author_association* replaces GitHub's value (``OWNER`` in the fixture).
    """
    merged = state == "merged"
    if provider == "gitlab":
        payload = copy.deepcopy(fixture_payload("gitlab_merge_request.json"))
        payload["project"]["path_with_namespace"] = repo
        action = {"open": "open", "draft": "open", "merged": "merge", "closed": "close"}[state]
        payload["user"]["username"] = merged_by if merged else author
        payload["object_attributes"].update(
            iid=number,
            title=title,
            description=body,
            source_branch=branch,
            target_branch=target,
            state={"open": "opened", "draft": "opened", "merged": "merged", "closed": "closed"}[state],
            draft=state == "draft",
            work_in_progress=state == "draft",
            updated_at=updated_at,
            action=action,
            merge_commit_sha="c48d3ae2e3a7b7f0c3b1b2ad1d9e9b5d0f3a7e21" if merged else None,
            url=f"https://forge.example.com/{repo}/-/merge_requests/{number}",
        )
        if external:
            payload["object_attributes"]["source_project_id"] = 4242
        return payload
    name = "github_pull_request.json" if provider == "github" else f"{provider}_pull_request.json"
    payload = copy.deepcopy(fixture_payload(name))
    payload["repository"]["full_name"] = repo
    payload["number"] = number
    payload["action"] = "closed" if state in ("merged", "closed") else "opened"
    pr = payload["pull_request"]
    pr.update(
        number=number,
        title=title,
        body=body,
        state="closed" if state in ("merged", "closed") else "open",
        draft=state == "draft",
        merged=merged,
        merged_at=updated_at if merged else None,
        merged_by={"login": merged_by} if merged else None,
        merge_commit_sha="c48d3ae2e3a7b7f0c3b1b2ad1d9e9b5d0f3a7e21" if merged else None,
        updated_at=updated_at,
        html_url=f"https://forge.example.com/{repo}/pull/{number}",
        user={"login": author},
    )
    pr["head"]["ref"] = branch
    pr["base"]["ref"] = target
    if external:
        if provider == "github":
            pr["head"]["repo"] = {"id": 4242, "name": "widgets", "full_name": "outsider/widgets", "fork": True}
        else:
            pr["head"]["repo_id"] = 4242
    if author_association is not None:
        pr["author_association"] = author_association
    return payload


def issues_payload(
    *,
    action: str = "opened",
    number: int = 8,
    issue_id: int = 2861440153,
    title: str = "Login form loses the password field on resize",
    body: str | None = "When the window is narrower than 600px the password field disappears.",
    login: str = "casey-example",
    user_type: str = "User",
    repo: str = REPO,
    repo_id: int | None = 186853002,
    private: bool = False,
    html_url: str | None = None,
    changes: dict[str, Any] | None = None,
    repo_updated_at: str | None = None,
    **issue: Any,
) -> dict[str, Any]:
    """A GitHub ``issues`` payload, built on its fixture; *issue* sets more of its issue (``state``, ``updated_at``)."""
    payload = copy.deepcopy(fixture_payload("github_issues.json"))
    payload["action"] = action
    payload["repository"].update(full_name=repo, private=private)
    if repo_id is None:
        payload["repository"].pop("id")
    else:
        payload["repository"]["id"] = repo_id
    payload["issue"].update(
        id=issue_id,
        number=number,
        title=title,
        body=body,
        html_url=html_url or f"https://forge.example.com/{repo}/issues/{number}",
        user={"login": login, "id": 58010001, "type": user_type},
        **issue,
    )
    if changes is not None:
        payload["changes"] = changes
    if repo_updated_at is not None:
        payload["repository"]["updated_at"] = repo_updated_at
    return payload


def comment_payload(
    *,
    action: str = "created",
    comment_id: int = 11,
    text: str | None = "It happens in Firefox as well.",
    author: str = "robin-example",
    author_type: str = "User",
    author_id: int = 58010002,
    written_at: str = "2026-12-20T10:01:00Z",
    changed_at: str | None = None,
    text_before: str | None = None,
    **issue: Any,
) -> dict[str, Any]:
    """A GitHub ``issue_comment`` payload; *issue* goes to :func:`issues_payload`."""
    payload = issues_payload(action=action, **issue)
    payload["comment"] = {
        "id": comment_id,
        "html_url": "https://forge.example.com/elsewhere",
        "user": {"login": author, "id": author_id, "type": author_type},
        "body": text,
        "created_at": written_at,
        "updated_at": changed_at or written_at,
        "author_association": "NONE",
    }
    if text_before is not None:
        payload["changes"] = {"body": {"from": text_before}}
    return payload


def signed_headers(
    provider: str, body: bytes, *, secret: str = SECRET, event: str = "push", delivery: str | None = None
) -> dict[str, str]:
    """The headers the forge sends with *body*."""
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json"}
    if provider == "github":
        headers |= {"X-GitHub-Event": event, "X-Hub-Signature-256": "sha256=" + digest}
        if delivery:
            headers["X-GitHub-Delivery"] = delivery
    elif provider == "gitlab":
        gitlab_event = {"push": "Push Hook", "ping": "Push Hook", "pull_request": "Merge Request Hook"}.get(
            event, event
        )
        headers |= {"X-Gitlab-Event": gitlab_event, "X-Gitlab-Token": secret}
        if delivery:
            headers["X-Gitlab-Event-UUID"] = delivery
    elif provider == "gitea":
        headers |= {"X-Gitea-Event": event, "X-Gitea-Signature": digest, "X-GitHub-Event": event}
        if delivery:
            headers["X-Gitea-Delivery"] = delivery
    else:
        headers |= {
            "X-Forgejo-Event": event,
            "X-Gitea-Event": event,
            "X-Forgejo-Signature": digest,
            "X-Gitea-Signature": digest,
        }
        if delivery:
            headers["X-Forgejo-Delivery"] = delivery
            headers["X-Gitea-Delivery"] = delivery
    return headers


def hook_path(integration: RepositoryIntegration) -> str:
    return f"/hooks/{integration.provider}/{integration.public_id}/"
