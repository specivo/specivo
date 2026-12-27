"""The deliveries the load check sends: signed GitHub issue and comment payloads about invented people."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

from bench.mirror.data import HOST, Repository

#: About as long as a filled-in bug report template.
_BODY = "\n\n".join(
    f"### Step {n}\n\nOpen the settings page, change the language and save. The form shows the old value again."
    for n in range(1, 13)
)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue_payload(repository: Repository, forge_id: int, number: int, *, action: str = "opened", **issue: Any) -> dict:
    """An ``issues`` payload of *repository*; *issue* sets more fields of its issue."""
    owner = repository.name.split("/")[0]
    web = f"https://{HOST}/{repository.name}"
    person = {"login": "casey-example", "id": 58_010_001, "type": "User", "html_url": f"https://{HOST}/casey-example"}
    # GitHub repeats some thirty API addresses in every payload; they make up most of its size.
    links = {f"{name}_url": f"https://api.{HOST}/repos/{repository.name}/{name}{{/sha}}" for name in _LINKS}
    return {
        "action": action,
        "issue": {
            "id": forge_id,
            "number": number,
            "title": f"The settings form forgets the language ({number})",
            "html_url": f"{web}/issues/{number}",
            "user": person,
            "labels": [],
            "state": "open",
            "state_reason": None,
            "assignees": [],
            "milestone": None,
            "created_at": _now(),
            "updated_at": _now(),
            "author_association": "NONE",
            "body": _BODY,
            **issue,
        },
        "repository": {
            "id": repository.forge_id,
            "name": repository.name.split("/")[1],
            "full_name": repository.name,
            "private": False,
            "owner": {"login": owner, "id": 21_031_067, "type": "Organization"},
            "html_url": web,
            "default_branch": "main",
            "updated_at": _now(),
            **links,
        },
        "sender": person,
    }


_LINKS = (
    "archive", "assignees", "blobs", "branches", "collaborators", "comments", "commits", "compare", "contents",
    "contributors", "deployments", "downloads", "events", "forks", "git_commits", "git_refs", "git_tags", "hooks",
    "issue_comment", "issue_events", "keys", "labels", "languages", "merges", "milestones", "notifications", "pulls",
    "releases", "stargazers", "statuses", "subscribers", "subscription", "tags", "teams", "trees",
)  # fmt: skip


def comment_payload(repository: Repository, forge_id: int, number: int, comment_id: int, *, action: str) -> dict:
    payload = issue_payload(repository, forge_id, number, action=action)
    payload["comment"] = {
        "id": comment_id,
        "user": {"login": "robin-example", "id": 58_010_002, "type": "User"},
        "body": f"It happens in Firefox as well ({action}).",
        "created_at": _now(),
        "updated_at": _now() if action == "created" else "2099-01-01T00:00:00Z",
        "author_association": "NONE",
    }
    return payload


def signed(repository: Repository, payload: dict, delivery: str, event: str = "issues") -> tuple[bytes, dict[str, str]]:
    """The body and the headers GitHub would send."""
    body = json.dumps(payload).encode()
    digest = hmac.new(repository.secret.encode(), body, hashlib.sha256).hexdigest()
    return body, {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": f"sha256={digest}",
    }
