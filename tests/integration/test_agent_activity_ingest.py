"""Agent activity ingest v1 over HTTP: anchors, levels, upserts, authorization, limits, visibility and examples.

The world: a private project ``ACTX`` with issues 1 and 2 and a private issue
9, and a second project ``ACTY``.

- ``bot``: a service account logging for itself and for others in ``ACTX``;
- ``bot2``: another reporter like ``bot``;
- ``teammate``: logs own usage in ``ACTX``;
- ``reader``: an ``ACTX`` member who may see issues but has no AI usage permission;
- ``outsider``: active, member of nothing.

Anchors are usage entries sent through the usage ingest first, as a reporter
does. Time is frozen at 2026-11-06 12:00 UTC.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.agent_activity_service import AgentActivityService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/agent-activity/ingest"
USAGE_URL = "/api/v1/ai-usage/ingest"
NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
DAY = "2026-11-05"
SESSION = "sess-actx-1"
SHA = "32fe3796ff2245cb43d05a41280745a53a12bd54"
EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "agent-activity" / "v1" / "examples"


@dataclass
class World:
    p: Project
    q: Project
    issues: dict[int, Issue]
    users: dict[str, User]
    roles: dict[str, Role]
    keys: dict[str, str]
    key_ids: dict[str, int]

    def auth(self, name: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.keys[name]}"}


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("specivo.services.agent_activity_ingest_service.utcnow", lambda: NOW)
    monkeypatch.setattr("specivo.services.ai_usage_ingest_service.utcnow", lambda: NOW)
    monkeypatch.setattr("specivo.services.ai_usage_service.utcnow", lambda: NOW)


async def _role(db: AsyncSession, name: str, permissions: list[str]) -> Role:
    role = Role(name=name, permissions=permissions, builtin=0, issues_visibility="default", ai_usage_visibility="own")
    db.add(role)
    await db.flush()
    return role


async def _member(db: AsyncSession, project: Project, user: User, role: Role) -> None:
    member = Member(project_id=project.id, user_id=user.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="Actx Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Actx Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Actx Normal")
    p = ProjectFactory.build(key="ACTX", identifier="actx", is_public=False)
    q = ProjectFactory.build(key="ACTY", identifier="acty", is_public=False)
    db.add_all([tracker, priority, p, q])
    await db.flush()

    users: dict[str, User] = {
        "bot": ServiceAccountFactory.build(login="actx-bot", status="active"),
        "bot2": ServiceAccountFactory.build(login="actx-bot2", status="active"),
        "teammate": UserFactory.build(login="actx-teammate", status="active"),
        "reader": UserFactory.build(login="actx-reader", status="active"),
        "outsider": UserFactory.build(login="actx-outsider", status="active"),
        "admin": AdminUserFactory.build(login="actx-admin", status="active"),
    }
    db.add_all(users.values())
    await db.flush()

    roles = {
        "runner": await _role(
            db, "Actx Runner", ["view_issues", "view_ai_usage", "log_ai_usage", "log_ai_usage_for_others"]
        ),
        "logger": await _role(db, "Actx Logger", ["view_issues", "view_ai_usage", "log_ai_usage"]),
        "viewer": await _role(db, "Actx Viewer", ["view_issues"]),
    }
    for name in ("bot", "bot2"):
        await _member(db, p, users[name], roles["runner"])
    await _member(db, p, users["teammate"], roles["logger"])
    await _member(db, p, users["reader"], roles["viewer"])
    await _member(db, q, users["teammate"], roles["logger"])

    def issue(project: Project, number: int, **kw: Any) -> Issue:
        built: Issue = IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=users["teammate"].id,
            sequence_number=number,
            subject=f"Activity item {number}",
            **kw,
        )
        return built

    issues = {1: issue(p, 1), 2: issue(p, 2), 9: issue(p, 9, is_private=True, assigned_to_id=users["bot"].id)}
    db.add_all(issues.values())
    await db.flush()

    keys: dict[str, str] = {}
    key_ids: dict[str, int] = {}
    service = ApiKeyService()
    for name in users:
        key, raw = await service.create_key(db, user_id=users[name].id, name=f"{name}-key", check_scope_access=False)
        keys[name], key_ids[name] = raw, key.id
    await db.commit()
    clear_role_cache(db)
    return World(p=p, q=q, issues=issues, users=users, roles=roles, keys=keys, key_ids=key_ids)


def usage(key: str, **kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "idempotency_key": key,
        "tool": "claude-code",
        "model": "claude-sonnet-4-5",
        "session_id": SESSION,
        "usage_date": DAY,
        "tokens": {"input": 1000, "output": 200},
        "attribution": {"issue_ref": "ACTX-1"},
    }
    values.update(kw)
    return values


def activity(key: str, usage_key: str = "u-main", **kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "idempotency_key": key,
        "usage_key": usage_key,
        "tool": "claude-code",
        "session_id": SESSION,
        "usage_date": DAY,
        "level": "counts",
        "activity_version": 1,
        "categories": {"read": {"count": 12, "seconds": 40}, "edit": {"count": 5, "seconds": 30}},
        "files_changed": 3,
        "lines_added": 40,
        "lines_removed": 7,
        "test_runs": {"count": 2, "failed": 1},
        "timeline": [["2026-11-05T09:00:00Z", "2026-11-05T09:30:00Z", "edit"]],
    }
    values.update(kw)
    return values


NAMES: dict[str, Any] = {
    "mcp_servers": [{"server": "specivo", "count": 3, "seconds": 4}],
    "commands": [{"name": "pytest", "count": 2, "failed": 1}],
    "files": [{"path": "src/app/login.py", "edits": 2, "added": 30, "removed": 5}],
    "files_outside": 1,
    "agent_type": "code-reviewer",
}
COMMITS: dict[str, Any] = {
    "commits": [{"sha": SHA, "branch": "feat/login", "subject": "feat: login", "committed_at": "2026-11-05T10:00:00Z"}]
}


CHANGE: dict[str, int] = {"edits": 1, "added": 1, "removed": 0}


def batch(*records: dict[str, Any], **kw: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": "specivo.agent-activity.v1",
        "client": {"name": "activity-tests", "version": "0.1.0"},
        "records": list(records),
    }
    body.update(kw)
    return body


async def post(client: AsyncClient, w: World, who: str, *records: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.post(URL, json=batch(*records), headers=w.auth(who))
    assert resp.status_code == 200, resp.text
    results: list[dict[str, Any]] = resp.json()["results"]
    return results


async def push_usage(client: AsyncClient, w: World, who: str, *records: dict[str, Any]) -> list[int]:
    resp = await client.post(
        USAGE_URL,
        json={"schema": "specivo.ai-usage.v1", "client": {"name": "activity-tests"}, "records": list(records)},
        headers=w.auth(who),
    )
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert all(r["error"] is None for r in results), results
    return [r["entry_id"] for r in results]


async def stored(db: AsyncSession, activity_id: int) -> AgentWorkActivity:
    stmt = (
        select(AgentWorkActivity).where(AgentWorkActivity.id == activity_id).execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one()


def error(result: dict[str, Any]) -> tuple[str, str | None]:
    assert result["status"] == "rejected"
    return result["error"]["code"], result["error"]["field"]


# ---------------------------------------------------------------------------
# GET
# ---------------------------------------------------------------------------


async def test_info_lists_versions_limits_levels_and_categories(client: AsyncClient, w: World) -> None:
    resp = await client.get(URL, headers=w.auth("bot"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["versions"] == ["specivo.agent-activity.v1"]
    assert (body["max_records"], body["max_bytes"], body["max_age_days"]) == (500, 1048576, 400)
    assert body["levels"] == ["counts", "names", "commits"]
    assert body["categories"] == ["read", "search", "edit", "shell", "test", "git", "web", "subagent", "mcp", "other"]
    assert body["limits"] == {
        "timeline": 300,
        "mcp_servers": 50,
        "commands": 100,
        "files": 200,
        "commits": 100,
        "models": 20,
    }
    assert body["optional_fields"] == ["active_seconds", "parent_thread", "models"]
    assert datetime.fromisoformat(body["server_time"]).tzinfo is not None
    assert (await client.get(URL + "/", headers=w.auth("bot"))).status_code == 200
    assert (await client.get(URL)).status_code == 401


# ---------------------------------------------------------------------------
# Upserts
# ---------------------------------------------------------------------------


async def test_each_level_is_stored_and_a_resend_is_unchanged(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    [entry_id] = await push_usage(client, w, "bot", usage("u-main"))
    results = await post(
        client,
        w,
        "bot",
        activity("a-counts", thread=None),
        activity("a-names", level="names", thread="t-sub", thread_kind="subagent", **NAMES),
        activity("a-commits", level="commits", thread="t-main", **NAMES, **COMMITS),
    )
    assert [r["status"] for r in results] == ["created"] * 3
    assert all(r["usage_entry_id"] == entry_id and r["revision"] == 1 for r in results)

    counts = await stored(db_session, results[0]["activity_id"])
    assert counts.user_id == counts.reporter_user_id == w.users["bot"].id
    assert counts.reporter_api_key_id == w.key_ids["bot"]
    assert (counts.usage_entry_id, counts.tool_slug, counts.external_session_id) == (entry_id, "claude-code", SESSION)
    assert (counts.level, counts.thread, counts.thread_kind, counts.activity_version) == ("counts", None, "main", 1)
    assert (counts.files_changed, counts.lines_added, counts.lines_removed) == (3, 40, 7)
    assert (counts.test_runs, counts.test_runs_failed, counts.subagents_spawned) == (2, 1, 0)
    assert counts.categories == {"read": {"count": 12, "seconds": 40}, "edit": {"count": 5, "seconds": 30}}
    assert counts.timeline == [["2026-11-05T09:00:00Z", "2026-11-05T09:30:00Z", "edit"]]
    assert counts.details == {}

    names = await stored(db_session, results[1]["activity_id"])
    assert names.thread_kind == "subagent"
    assert names.details == NAMES
    commits = await stored(db_session, results[2]["activity_id"])
    assert commits.details == {**NAMES, **COMMITS}

    again = await post(
        client,
        w,
        "bot",
        activity("a-counts", thread=None),
        activity("a-names", level="names", thread="t-sub", thread_kind="subagent", **NAMES),
        activity("a-commits", level="commits", thread="t-main", **NAMES, **COMMITS),
    )
    assert [r["status"] for r in again] == ["unchanged"] * 3
    assert [r["activity_id"] for r in again] == [r["activity_id"] for r in results]
    assert all(r["revision"] == 1 for r in again)


async def test_a_change_is_an_update_and_a_lower_level_clears_the_details(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    [first] = await post(client, w, "bot", activity("a-1", level="commits", **NAMES, **COMMITS))
    [changed] = await post(client, w, "bot", activity("a-1", level="commits", files_changed=4, **NAMES, **COMMITS))
    assert (changed["status"], changed["revision"], changed["activity_id"]) == ("updated", 2, first["activity_id"])

    [lowered] = await post(client, w, "bot", activity("a-1", files_changed=4, timeline=None))
    assert (lowered["status"], lowered["revision"]) == ("updated", 3)
    row = await stored(db_session, first["activity_id"])
    assert (row.level, row.details, row.timeline, row.files_changed) == ("counts", {}, [], 4)


async def test_the_same_timeline_in_another_offset_is_unchanged(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    await post(client, w, "bot", activity("a-tz"))
    [again] = await post(
        client,
        w,
        "bot",
        activity("a-tz", timeline=[["2026-11-05T16:00:00+07:00", "2026-11-05T16:30:00+07:00", "edit"]]),
    )
    assert again["status"] == "unchanged"


async def test_unknown_properties_are_ignored_and_never_stored(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    [result] = await post(client, w, "bot", activity("a-unknown", prompt="SECRET-CANARY", tool_version="2.0"))
    assert result["status"] == "created"
    assert [warning["code"] for warning in result["warnings"]] == ["unknown_fields"]
    row = await stored(db_session, result["activity_id"])
    dump = json.dumps([row.categories, row.timeline, row.details, row.thread, row.external_session_id])
    assert "SECRET-CANARY" not in dump


async def test_unknown_keys_with_dots_are_ignored_not_fatal(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    raw = activity("a-dots", level="names", **NAMES)
    raw.update({"test_runs.count": 1, "files.0.path": 1, "commands.0": 1})
    [result] = await post(client, w, "bot", raw)
    assert result["status"] == "created"
    row = await stored(db_session, result["activity_id"])
    assert (row.test_runs, row.details["files"]) == (2, NAMES["files"])


async def test_summary_counts_each_status(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    await post(client, w, "bot", activity("a-s1"))
    resp = await client.post(
        URL,
        json=batch(activity("a-s1"), activity("a-s2"), activity("a-s3", level="counts", files=[])),
        headers=w.auth("bot"),
    )
    assert resp.json()["summary"] == {"received": 3, "created": 1, "updated": 0, "unchanged": 1, "rejected": 1}


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------


async def test_record_rules_reject_with_the_right_code_and_field(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    results = await post(
        client,
        w,
        "bot",
        activity("a-r1", files=[{"path": "src/a.py", "edits": 1, "added": 1, "removed": 0}]),
        activity("a-r2", level="names", commits=[{"sha": SHA}]),
        activity("a-r3", categories={"browse": {"count": 1, "seconds": 1}}),
        activity(
            "a-r4", level="names", files=[{"path": "/home/someone/secret.txt", "edits": 1, "added": 1, "removed": 0}]
        ),
        activity(
            "a-r5", level="names", files=[{"path": "src/../../../etc/passwd", "edits": 1, "added": 1, "removed": 0}]
        ),
        activity("a-r6", level="names", commands=[{"name": "curl https://example.com/x", "count": 1, "failed": 0}]),
        activity("a-ok"),
    )
    assert [error(r) for r in results[:6]] == [
        ("invalid_record", "files"),
        ("invalid_record", "commits"),
        ("invalid_record", "categories"),
        ("invalid_record", "files.0.path"),
        ("invalid_record", "files.0.path"),
        ("invalid_record", "commands.0.name"),
    ]
    text = json.dumps(results)
    for leaked in ("/home/someone", "etc/passwd", "example.com"):
        assert leaked not in text
    assert results[6]["status"] == "created"
    count = await db_session.scalar(select(func.count()).select_from(AgentWorkActivity))
    assert count == 1


async def test_activity_past_a_shorter_retention_is_expired_and_not_stored(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    # Retention 30 days at 2026-11-06: 2026-10-07 is the first day kept.
    old_day, kept_day = "2026-10-06", "2026-10-07"
    await push_usage(
        client,
        w,
        "bot",
        usage("u-old", usage_date=old_day),
        usage("u-kept", usage_date=kept_day),
    )
    with patch.object(get_settings(), "agent_activity_retention_days", 30):
        info = (await client.get(URL, headers=w.auth("bot"))).json()
        results = await post(
            client,
            w,
            "bot",
            activity("a-old", usage_key="u-old", usage_date=old_day, timeline=[]),
            activity("a-kept", usage_key="u-kept", usage_date=kept_day, timeline=[]),
        )
    assert info["max_age_days"] == 30
    assert error(results[0]) == ("expired", "usage_date")
    assert results[1]["status"] == "created"
    keys = await db_session.scalars(select(AgentWorkActivity.idempotency_key))
    assert sorted(keys) == ["a-kept"]


async def test_with_activity_kept_forever_the_ingest_age_limit_still_applies(client: AsyncClient, w: World) -> None:
    with patch.object(get_settings(), "agent_activity_retention_days", 0):
        info = (await client.get(URL, headers=w.auth("bot"))).json()
        [result] = await post(client, w, "bot", activity("a-ancient", usage_date="2025-01-01", timeline=[]))
    assert info["max_age_days"] == 400
    assert error(result) == ("invalid_record", "usage_date")


async def test_a_missing_anchor_is_usage_not_found(client: AsyncClient, w: World) -> None:
    [result] = await post(client, w, "bot", activity("a-missing", usage_key="u-never-sent"))
    assert error(result) == ("usage_not_found", "usage_key")
    # Another person's entry with that key is not this user's anchor either.
    await push_usage(client, w, "teammate", usage("u-teammate"))
    [result] = await post(client, w, "bot", activity("a-other", usage_key="u-teammate"))
    assert error(result) == ("usage_not_found", "usage_key")


async def test_an_anchor_reported_by_another_account_is_key_conflict(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot2", usage("u-by-bot2", on_behalf_of="actx-bot"))
    [result] = await post(client, w, "bot", activity("a-foreign", usage_key="u-by-bot2"))
    assert error(result) == ("key_conflict", "usage_key")


async def test_an_activity_key_of_another_reporter_is_key_conflict(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot2", usage("u-by-bot2", on_behalf_of="actx-bot"))
    [theirs] = await post(client, w, "bot2", activity("a-shared", usage_key="u-by-bot2", on_behalf_of="actx-bot"))
    assert theirs["status"] == "created"
    await push_usage(client, w, "bot", usage("u-main"))
    [mine] = await post(client, w, "bot", activity("a-shared"))
    assert error(mine) == ("key_conflict", "idempotency_key")


@pytest.mark.parametrize(
    "changes",
    [{"tool": "codex"}, {"session_id": "another-session"}, {"usage_date": "2026-11-04"}],
    ids=["tool", "session", "day"],
)
async def test_an_anchor_of_another_tool_session_or_day_is_refused(
    client: AsyncClient, w: World, changes: dict[str, Any]
) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    [result] = await post(client, w, "bot", activity("a-mismatch", **changes))
    assert error(result) == ("invalid_record", "usage_key")


async def test_duplicate_key_in_one_batch_is_rejected(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    first, second = await post(client, w, "bot", activity("a-dup"), activity("a-dup"))
    assert first["status"] == "created"
    assert error(second) == ("duplicate_key", "idempotency_key")


async def test_a_reporter_who_may_no_longer_log_there_is_forbidden(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "teammate", usage("u-teammate"))
    await db_session.execute(
        update(Role).where(Role.id == w.roles["logger"].id).values(permissions=["view_issues", "view_ai_usage"])
    )
    await db_session.commit()
    clear_role_cache(db_session)
    [result] = await post(client, w, "teammate", activity("a-revoked", usage_key="u-teammate"))
    assert error(result)[0] == "forbidden"


async def test_unassigned_anchors_take_ones_own_activity(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "outsider", usage("u-loose", attribution=None))
    [result] = await post(client, w, "outsider", activity("a-loose", usage_key="u-loose"))
    assert result["status"] == "created"


# ---------------------------------------------------------------------------
# On behalf
# ---------------------------------------------------------------------------


async def test_on_behalf_allowed_and_audited_without_content(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    [entry_id] = await push_usage(client, w, "bot", usage("u-tm", on_behalf_of="actx-teammate"))
    [result] = await post(
        client, w, "bot", activity("a-tm", usage_key="u-tm", on_behalf_of="ACTX-TEAMMATE", level="names", **NAMES)
    )
    assert result["status"] == "created"
    row = await stored(db_session, result["activity_id"])
    assert (row.user_id, row.reporter_user_id, row.usage_entry_id) == (
        w.users["teammate"].id,
        w.users["bot"].id,
        entry_id,
    )
    [unchanged] = await post(
        client, w, "bot", activity("a-tm", usage_key="u-tm", on_behalf_of="actx-teammate", level="names", **NAMES)
    )
    assert unchanged["status"] == "unchanged"

    events = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type == AuditEvent.AI_USAGE_ACTIVITY_REPORTED_FOR_OTHER.value
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1  # the unchanged resend writes nothing
    [event] = events
    assert event.user_id == w.users["bot"].id
    assert event.resource_type == "agent_work_activity"
    assert event.project_id == w.p.id
    assert event.details["activity_id"] == result["activity_id"]
    assert event.details["entry_id"] == entry_id
    assert event.details["target_login"] == "actx-teammate"
    assert event.details["level"] == "names"
    dump = json.dumps(event.details)
    assert "src/app/login.py" not in dump and "pytest" not in dump and "code-reviewer" not in dump


async def test_on_behalf_never_tells_logins_apart(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot", usage("u-tm", on_behalf_of="actx-teammate"))
    results = await post(
        client,
        w,
        "bot",
        activity("a-ob1", usage_key="u-tm", on_behalf_of="no-such-login"),
        activity("a-ob2", usage_key="u-tm", on_behalf_of="actx-outsider"),
        activity("a-ob3", usage_key="u-none", on_behalf_of="actx-teammate"),
    )
    assert [error(r) for r in results] == [("usage_not_found", "usage_key")] * 3
    assert len({r["error"]["message"] for r in results}) == 1


async def test_on_behalf_without_the_right_is_forbidden(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "teammate", usage("u-teammate"))
    results = await post(
        client,
        w,
        "reader",
        activity("a-ob4", usage_key="u-teammate", on_behalf_of="actx-teammate"),
        activity("a-ob5", usage_key="u-teammate", on_behalf_of="no-such-login"),
    )
    assert [error(r) for r in results] == [("forbidden", "on_behalf_of")] * 2


async def test_on_behalf_where_the_right_was_withdrawn_is_forbidden(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "bot", usage("u-tm", on_behalf_of="actx-teammate"))
    # The bot keeps the right in another project, so it may log for others somewhere, but not in ACTX.
    await _member(db_session, w.q, w.users["bot"], w.roles["runner"])
    await db_session.execute(
        update(Role).where(Role.id == w.roles["runner"].id).values(permissions=["view_issues", "log_ai_usage"])
    )
    other = await _role(db_session, "Acty Runner", ["log_ai_usage_for_others"])
    member = (
        await db_session.execute(select(Member).where(Member.project_id == w.q.id, Member.user_id == w.users["bot"].id))
    ).scalar_one()
    db_session.add(MemberRole(member_id=member.id, role_id=other.id))
    await db_session.commit()
    clear_role_cache(db_session)
    [result] = await post(client, w, "bot", activity("a-ob6", usage_key="u-tm", on_behalf_of="actx-teammate"))
    assert error(result) == ("forbidden", "on_behalf_of")


# ---------------------------------------------------------------------------
# Anchors: cascade, moves, visibility
# ---------------------------------------------------------------------------


async def test_deleting_the_anchor_entry_deletes_its_activity(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    [entry_id, other_id] = await push_usage(client, w, "bot", usage("u-main"), usage("u-other", session_id="s-2"))
    await post(
        client,
        w,
        "bot",
        activity("a-c1"),
        activity("a-c2", thread="t2"),
        activity("a-c3", usage_key="u-other", session_id="s-2"),
    )
    await db_session.execute(delete(AiUsageEntry).where(AiUsageEntry.id == entry_id))
    await db_session.commit()
    rows = (await db_session.execute(select(AgentWorkActivity.usage_entry_id))).scalars().all()
    assert rows == [other_id]


async def test_activity_follows_its_anchor_and_is_visible_only_with_it(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    [entry_id] = await push_usage(client, w, "teammate", usage("u-teammate"))
    [result] = await post(client, w, "teammate", activity("a-vis", usage_key="u-teammate"))
    service = AgentActivityService()

    async def seen(name: str) -> list[int]:
        clear_role_cache(db_session)
        rows = await service.for_entries(db_session, w.users[name], w.p, [entry_id])
        return [row.id for row in rows]

    assert await seen("teammate") == [result["activity_id"]]
    assert await seen("admin") == [result["activity_id"]]
    assert await seen("reader") == []  # no view_ai_usage
    assert await seen("outsider") == []
    assert await seen("bot") == []  # AI usage visibility "own": neither theirs nor reported by them

    # A person moves the entry to another issue: the activity row is untouched and reads follow the entry.
    await db_session.execute(update(AiUsageEntry).where(AiUsageEntry.id == entry_id).values(issue_id=w.issues[2].id))
    await db_session.commit()
    row = await stored(db_session, result["activity_id"])
    assert row.usage_entry_id == entry_id
    assert await seen("teammate") == [result["activity_id"]]

    # In another project the entry is not this project's: nothing to read here.
    await db_session.execute(
        update(AiUsageEntry).where(AiUsageEntry.id == entry_id).values(project_id=w.q.id, issue_id=None)
    )
    await db_session.commit()
    assert await seen("teammate") == []
    assert await service.for_entries(db_session, w.users["teammate"], w.p, []) == []


async def test_activity_on_a_private_issue_is_hidden_with_its_entry(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    [entry_id, public_id] = await push_usage(
        client, w, "bot", usage("u-private", attribution={"issue_ref": "ACTX-9"}), usage("u-public", session_id="s-p")
    )
    await post(
        client,
        w,
        "bot",
        activity("a-private", usage_key="u-private"),
        activity("a-public", usage_key="u-public", session_id="s-p"),
    )
    all_role = await _role(db_session, "Actx All Usage", ["view_issues", "view_ai_usage"])
    all_role.ai_usage_visibility = "all"
    member = (
        await db_session.execute(
            select(Member).where(Member.project_id == w.p.id, Member.user_id == w.users["reader"].id)
        )
    ).scalar_one()
    db_session.add(MemberRole(member_id=member.id, role_id=all_role.id))
    await db_session.commit()
    clear_role_cache(db_session)
    service = AgentActivityService()
    assert await service.for_entries(db_session, w.users["reader"], w.p, [entry_id]) == []
    assert len(await service.for_entries(db_session, w.users["reader"], w.p, [entry_id, public_id])) == 1
    assert len(await service.for_entries(db_session, w.users["bot"], w.p, [entry_id])) == 1


# ---------------------------------------------------------------------------
# Envelope and limits
# ---------------------------------------------------------------------------


async def test_envelope_errors(client: AsyncClient, w: World) -> None:
    async def send(content: bytes | str) -> Response:
        return await client.post(URL, content=content, headers={**w.auth("bot"), "Content-Type": "application/json"})

    resp = await send("{not json")
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (400, "invalid_json")
    resp = await send("[]")
    assert resp.json()["errors"][0]["code"] == "invalid_batch"
    resp = await send(json.dumps(batch(activity("a-e"), schema="specivo.ai-usage.v1")))
    assert resp.status_code == 400
    assert resp.json()["errors"][0]["code"] == "unsupported_schema"
    assert resp.json()["errors"][0]["details"] == {"supported": ["specivo.agent-activity.v1"]}
    resp = await send(json.dumps(batch(activity("a-e"), client={"version": "1"})))
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (400, "invalid_batch")
    resp = await send(json.dumps(batch()))
    assert resp.status_code == 400
    nested: Any = []
    for _ in range(40):
        nested = [nested]
    resp = await send(json.dumps(batch(activity("a-e"), deep=nested)))
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (400, "invalid_batch")
    resp = await send(json.dumps(batch(activity("a-e"), extra_top_level=True)))
    assert resp.status_code == 200
    assert resp.json()["warnings"][0]["code"] == "unknown_fields"


async def test_batch_limits(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    resp = await client.post(URL, json=batch(*(activity(f"a-many-{i}") for i in range(501))), headers=w.auth("bot"))
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (413, "batch_too_large")

    padded = json.dumps(batch(activity("a-big"))) + " " * (1024 * 1024)
    resp = await client.post(URL, content=padded, headers={**w.auth("bot"), "Content-Type": "application/json"})
    assert resp.status_code == 413

    exactly = batch(*(activity(f"a-max-{i}", thread=f"t{i}") for i in range(500)))
    resp = await client.post(URL, json=exactly, headers=w.auth("bot"))
    assert resp.status_code == 200
    assert resp.json()["summary"]["created"] == 500


async def test_requires_authentication(client: AsyncClient) -> None:
    resp = await client.post(URL, json=batch(activity("a-anon")))
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Published examples
# ---------------------------------------------------------------------------


async def _example_anchors(client: AsyncClient, w: World) -> None:
    anchor = usage("example-usage-anchor", session_id="example-session")
    teammate = usage("example-usage-teammate", session_id="example-session", on_behalf_of="actx-teammate")
    await push_usage(client, w, "bot", anchor, teammate)


def _example(name: str) -> dict[str, Any]:
    body: dict[str, Any] = json.loads((EXAMPLES / name).read_text())
    for record in body["records"]:
        if record.get("on_behalf_of") == "example-teammate":
            record["on_behalf_of"] = "actx-teammate"
    return body


async def test_valid_examples_replay_through_the_endpoint(client: AsyncClient, w: World) -> None:
    await _example_anchors(client, w)
    expected = json.loads((EXAMPLES / "expected.json").read_text())["valid"]
    for name, answers in sorted(expected.items()):
        body = _example(f"valid/{name}")
        resp = await client.post(URL, json=body, headers=w.auth("bot"))
        assert resp.status_code == 200, (name, resp.text)
        results = resp.json()["results"]
        assert [(r["status"], r["error"]) for r in results] == [(a["status"], a["error"]) for a in answers], name


async def test_invalid_examples_get_the_documented_answers(client: AsyncClient, w: World) -> None:
    await _example_anchors(client, w)
    expected = json.loads((EXAMPLES / "expected.json").read_text())["invalid"]
    for name, outcome in sorted(expected.items()):
        resp = await client.post(URL, json=_example(f"invalid/{name}"), headers=w.auth("bot"))
        if "http_status" in outcome:
            assert resp.status_code == outcome["http_status"], name
            assert resp.json()["errors"][0]["code"] == outcome["code"], name
            continue
        assert resp.status_code == 200, (name, resp.text)
        got = [error(r) for r in resp.json()["results"]]
        assert got == [(r["code"], r["field"]) for r in outcome["records"]], name


async def test_a_push_opens_no_agent_session(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    from specivo.models.agent_session import AgentSession

    await push_usage(client, w, "bot", usage("u-main"))
    assert (await client.get(URL, headers=w.auth("bot"))).status_code == 200
    assert (await client.get(URL + "/", headers=w.auth("bot"))).status_code == 200
    [result] = await post(client, w, "bot", activity("a-nosess"))
    assert result["status"] == "created", result
    resp = await client.post(URL + "/", json=batch(activity("a-nosess-2")), headers=w.auth("bot"))
    assert resp.status_code == 200, resp.text

    count = await db_session.scalar(
        select(func.count()).select_from(AgentSession).where(AgentSession.user_id == w.users["bot"].id)
    )
    assert count == 0


# ---------------------------------------------------------------------------
# Agent sessions read model
# ---------------------------------------------------------------------------


async def test_ingest_queues_the_rebuild_of_the_touched_client_session(
    client: AsyncClient, db_session: AsyncSession, w: World, _no_agent_session_rebuild_queue: Any
) -> None:
    """Each committed batch queues one rebuild of its client sessions; the rows are right once it ran."""
    from specivo.models.agent_work_session import AgentWorkSession
    from specivo.services.agent_work_session_rebuilds import wait_for_hand_offs
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    queued = _no_agent_session_rebuild_queue
    bot = w.users["bot"].id
    await push_usage(client, w, "bot", usage("u-main"))
    wait_for_hand_offs()
    assert [call.kwargs["args"] for call in queued.call_args_list] == [[bot, [SESSION]]]

    # Within the window a second batch queues nothing more; after the task cleared the key it does.
    await post(client, w, "bot", activity("a-main"))
    wait_for_hand_offs()
    assert queued.call_count == 1
    await redis_delete(bot)
    await post(client, w, "bot", activity("a-sub", thread="t-sub", thread_kind="subagent"))
    wait_for_hand_offs()
    assert queued.call_count == 2
    # A resend that changes nothing queues nothing.
    await redis_delete(bot)
    await post(client, w, "bot", activity("a-sub", thread="t-sub", thread_kind="subagent"))
    wait_for_hand_offs()
    assert queued.call_count == 2

    await AgentWorkSessionService().rebuild(db_session, bot, SESSION)  # what the queued task does
    rows = (
        await db_session.execute(
            select(AgentWorkSession.thread, AgentWorkSession.thread_kind).where(
                AgentWorkSession.user_id == bot, AgentWorkSession.external_session_id == SESSION
            )
        )
    ).all()
    assert sorted(rows, key=lambda r: r.thread or "") == [(None, "main"), ("t-sub", "subagent")]


async def redis_delete(user_id: int) -> None:
    import os

    import redis.asyncio as aioredis

    from specivo.services.agent_work_session_rebuilds import dedup_key

    redis = aioredis.from_url(os.environ["REDIS_URL"])
    await redis.delete(dedup_key(user_id, SESSION))
    await redis.aclose()


# ---------------------------------------------------------------------------
# Optional fields: active_seconds, parent_thread, models
# ---------------------------------------------------------------------------

TOKENS0 = {"input": 0, "output": 0, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0, "reasoning": 0}


def model(name: str = "claude-sonnet-4-5", requests: int = 2, **tokens: int) -> dict[str, Any]:
    return {"model": name, "requests": requests, "tokens": {**TOKENS0, **tokens}}


def thread_record(key: str, usage_key: str = "u-main", **kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "thread": "c0ffee01",
        "thread_kind": "subagent",
        "active_seconds": 300,
        "parent_thread": "c0ffee00",
        "models": [model(input=600, output=150)],
    }
    values.update(kw)
    return activity(key, usage_key, **values)


async def test_the_optional_fields_are_stored_compared_and_cleared(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "bot", usage("u-main"))
    [created] = await post(client, w, "bot", thread_record("a-thread"))
    assert (created["status"], created["warnings"]) == ("created", [])
    row = await stored(db_session, created["activity_id"])
    assert (row.active_seconds, row.parent_thread) == (300, "c0ffee00")
    assert row.thread_usage == [model(input=600, output=150)]

    [same] = await post(client, w, "bot", thread_record("a-thread"))
    assert (same["status"], same["revision"]) == ("unchanged", 1)
    for change in ({"active_seconds": 301}, {"parent_thread": "c0ffee09"}, {"models": [model(input=601, output=150)]}):
        [changed] = await post(client, w, "bot", thread_record("a-thread", **change))
        assert changed["status"] == "updated", change
        [back] = await post(client, w, "bot", thread_record("a-thread"))
        assert back["status"] == "updated", change

    # A resend that leaves them out (a lower-data reporter) clears them: SQL NULL, not JSON null.
    [cleared] = await post(client, w, "bot", activity("a-thread", thread="c0ffee01", thread_kind="subagent"))
    assert cleared["status"] == "updated"
    row = await stored(db_session, created["activity_id"])
    assert (row.active_seconds, row.parent_thread, row.thread_usage) == (None, None, None)
    nulls = await db_session.scalar(
        select(func.count())
        .select_from(AgentWorkActivity)
        .where(AgentWorkActivity.id == row.id, AgentWorkActivity.thread_usage.is_(None))
    )
    assert nulls == 1
    [again] = await post(client, w, "bot", activity("a-thread", thread="c0ffee01", thread_kind="subagent"))
    assert again["status"] == "unchanged"


async def test_models_above_the_reported_usage_are_refused_without_echoing_values(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await push_usage(client, w, "bot", usage("u-main", tokens={"input": 1000, "output": 200, "cache_read": 50}))
    results = await post(
        client,
        w,
        "bot",
        thread_record("over-input", models=[model(input=1001)]),
        thread_record("over-class", models=[model(cache_write_5m=1)]),
        thread_record("unknown-model", models=[model("lab-model-x", input=1)]),
        thread_record("second-item", models=[model("lab-model-y"), model(input=999, output=201)]),
        thread_record("exact", models=[model(input=1000, output=200, cache_read=50)]),
        thread_record("zero-unknown", models=[model("lab-model-z", requests=0)]),
    )
    assert [error(r) for r in results[:4]] == [
        ("invalid_record", "models.0"),
        ("invalid_record", "models.0"),
        ("invalid_record", "models.0"),
        ("invalid_record", "models.1"),
    ]
    for result in results[:4]:
        message = result["error"]["message"]
        assert "1001" not in message and "claude-sonnet" not in message and "lab-model" not in message
    assert [r["status"] for r in results[4:]] == ["created", "created"]
    stored_keys = (await db_session.execute(select(AgentWorkActivity.idempotency_key))).scalars().all()
    assert sorted(stored_keys) == ["exact", "zero-unknown"]


async def test_the_totals_rule_counts_every_segment_and_excluded_entry_of_the_day(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    ids = await push_usage(
        client,
        w,
        "bot",
        usage("u-main", tokens={"input": 600}),
        usage("u-seg2", tokens={"input": 400}, attribution={"issue_ref": "ACTX-2"}),
        usage("u-other-day", tokens={"input": 5000}, usage_date="2026-11-04"),
    )
    await db_session.execute(update(AiUsageEntry).where(AiUsageEntry.id == ids[1]).values(excluded_at=NOW))
    await db_session.commit()
    [fits, over] = await post(
        client,
        w,
        "bot",
        thread_record("fits", models=[model(input=1000)]),
        thread_record("over", models=[model(input=1001)]),
    )
    assert fits["status"] == "created"
    assert error(over) == ("invalid_record", "models.0")


async def test_usage_another_account_reported_does_not_count(client: AsyncClient, w: World) -> None:
    await push_usage(client, w, "bot", usage("u-main", tokens={"input": 100}))
    await push_usage(client, w, "bot2", usage("u-bot2", tokens={"input": 10000}, on_behalf_of="actx-bot"))
    [result] = await post(client, w, "bot", thread_record("t", models=[model(input=101)]))
    assert error(result) == ("invalid_record", "models.0")


async def test_on_behalf_the_totals_are_the_target_users(client: AsyncClient, w: World) -> None:
    await push_usage(
        client,
        w,
        "bot",
        usage("u-team", tokens={"input": 300}, on_behalf_of="actx-teammate"),
        usage("u-main", tokens={"input": 5000}),
    )
    fits = thread_record("t-fit", "u-team", on_behalf_of="actx-teammate", models=[model(input=300)])
    over = thread_record("t-over", "u-team", on_behalf_of="actx-teammate", models=[model(input=301)])
    [ok, refused] = await post(client, w, "bot", fits, over)
    assert ok["status"] == "created"
    assert error(refused) == ("invalid_record", "models.0")


async def test_the_totals_are_read_once_per_batch(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    await push_usage(client, w, "bot", usage("u-main", tokens={"input": 100000}))
    records = [thread_record(f"q-{n}", thread=f"thr{n:04d}", models=[model(input=10)]) for n in range(40)]
    records.append(activity("q-plain"))

    def total_reads(statements: list[str]) -> list[str]:
        return [s for s in statements if "ai_usage_entries.model" in s and "sum(" in s.lower()]

    with recorded_statements(db_session) as statements:
        results = await post(client, w, "bot", *records)
    assert all(r["status"] == "created" for r in results)
    assert len(total_reads(statements)) == 1
    with recorded_statements(db_session) as statements:
        await post(client, w, "bot", activity("q-plain-2"))
    assert total_reads(statements) == []  # no record carries models: no read
