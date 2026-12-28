"""``scripts/replay_github_issues.py`` as a module, and GitHub's side of what it reads."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "replay_github_issues.py"
REPO_ID = 186853002


def load_script() -> ModuleType:
    """A fresh module of the script."""
    name = "specivo_replay_github_issues_under_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclasses look their module up while it loads.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[name]
    return module


def rest_issue(number: int, **changes: Any) -> dict[str, Any]:
    """An open issue as GitHub's REST API lists it."""
    return {
        "id": 9000 + number,
        "number": number,
        "title": f"Problem {number}",
        "body": "It does not work.",
        "state": "open",
        "html_url": f"https://github.com/example-org/widgets/issues/{number}",
        "user": {"login": "casey-example", "id": 58010001, "type": "User"},
        "author_association": "NONE",
        "labels": [],
        "assignees": [],
        "milestone": None,
        "created_at": "2026-03-01T10:00:00Z",
        "updated_at": "2026-03-02T10:00:00Z",
        **changes,
    }


def rest_repository(name: str = "example-org/widgets", *, private: bool = False) -> bytes:
    """The repository as GitHub's REST API describes it, cut to what matters."""
    return json.dumps(
        {"id": REPO_ID, "full_name": name, "private": private, "updated_at": "2026-12-01T00:00:00Z"}
    ).encode()
