"""Unattended agent runs: the one issue a session created, when it marked none, gets its usage.

The world: project ``UNAT`` with issues 1 to 3, a second project ``UNAU``
(issue 1) where the bot may read but not log, and a project ``UNAV`` the bot
is no member of (issue 1). ``bot`` is
a service account (the Hermes agent) logging its own usage in ``UNAT``.

The observed shape: a cron session's MCP window declares the client session
id, creates one issue near the end (an ``issue_created`` audit row on the
window), marks nothing, and its usage arrives with the project only.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import AgentSessionMark, AgentWorkSession, AgentWorkSessionIssue
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.agent_timeline_service import AgentTimelineService
from specivo.services.agent_work_session_service import AgentWorkSessionService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent
from specivo.services.unattended_attribution import (
    attribute_entry,
    backfill_unattended_entries,
    unattended_created_issue,
)
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/ai-usage/ingest"
# Recent, so the audit rows land in a live partition and the read model sees fresh windows.
START = (utcnow() - timedelta(hours=3)).replace(microsecond=0)
DAY = START.date().isoformat()
SESSION = "cron-digest-1"


@dataclass
class World:
    p: Project
    q: Project
    r: Project
    issues: dict[int, Issue]
    q_issue: Issue
    r_issue: Issue
    users: dict[str, User]
    keys: dict[str, str]
    key_ids: dict[str, int]

    def auth(self, name: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.keys[name]}"}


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
    status = StatusFactory.build(name="Unat Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Unat Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Unat Normal")
    p = ProjectFactory.build(key="UNAT", identifier="unat", is_public=False)
    q = ProjectFactory.build(key="UNAU", identifier="unau", is_public=False)
    r = ProjectFactory.build(key="UNAV", identifier="unav", is_public=False)
    db.add_all([tracker, priority, p, q, r])
    await db.flush()

    users: dict[str, User] = {
        "bot": ServiceAccountFactory.build(login="unat-bot", status="active"),
        "teammate": UserFactory.build(login="unat-teammate", status="active"),
        "admin": AdminUserFactory.build(login="unat-admin", status="active"),
    }
    db.add_all(users.values())
    await db.flush()

    runner = await _role(db, "Unat Runner", ["view_issues", "view_ai_usage", "log_ai_usage", "add_issues"])
    viewer = await _role(db, "Unat Viewer", ["view_issues"])
    await _member(db, p, users["bot"], runner)
    await _member(db, q, users["bot"], viewer)
    await _member(db, p, users["teammate"], runner)
    await _member(db, r, users["teammate"], runner)

    def issue(project: Project, number: int) -> Issue:
        built: Issue = IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=users["bot"].id,
            sequence_number=number,
            subject=f"Digest {number}",
        )
        return built

    issues = {n: issue(p, n) for n in (1, 2, 3)}
    q_issue, r_issue = issue(q, 1), issue(r, 1)
    db.add_all([*issues.values(), q_issue, r_issue])
    await db.flush()

    keys: dict[str, str] = {}
    key_ids: dict[str, int] = {}
    service = ApiKeyService()
    for name in ("bot", "teammate"):
        key, raw = await service.create_key(db, user_id=users[name].id, name=f"{name}-key", check_scope_access=False)
        keys[name], key_ids[name] = raw, key.id
    limited, raw = await service.create_key(
        db, user_id=users["bot"].id, name="bot-limited", scopes={"projects": [q.key]}, check_scope_access=False
    )
    keys["bot_limited"], key_ids["bot_limited"] = raw, limited.id
    await db.commit()
    clear_role_cache(db)
    return World(
        p=p, q=q, r=r, issues=issues, q_issue=q_issue, r_issue=r_issue, users=users, keys=keys, key_ids=key_ids
    )


async def window(
    db: AsyncSession,
    w: World,
    user: str = "bot",
    external_id: str | None = SESSION,
    *,
    parent: AgentSession | None = None,
    issue: Issue | None = None,
) -> AgentSession:
    row = AgentSession(
        api_key_id=w.key_ids[user],
        user_id=w.users[user].id,
        issue_id=issue.id if issue is not None else None,
        client_type="mcp",
        client_name="python-httpx",
        external_session_id=external_id,
        parent_session_id=parent.id if parent is not None else None,
        started_at=START,
        last_activity_at=START + timedelta(minutes=8),
    )
    db.add(row)
    await db.commit()
    return row


async def audit(db: AsyncSession, row: AgentSession, event: AuditEvent, minute: int, **details: Any) -> None:
    db.add(
        SecurityAuditLog(
            event_type=event.value,
            user_id=row.user_id,
            agent_session_id=row.id,
            details={"source": "mcp", **details},
            created_at=START + timedelta(minutes=minute),
        )
    )
    await db.commit()


async def created(db: AsyncSession, row: AgentSession, issue: Issue, minute: int = 8) -> None:
    await audit(db, row, AuditEvent.ISSUE_CREATED, minute, tool="create_issue", issue_ref=issue.display_key)


async def mark(db: AsyncSession, row: AgentSession, issue: Issue) -> None:
    db.add(
        AgentSessionMark(
            agent_session_id=row.id,
            issue_id=issue.id,
            first_marked_at=START + timedelta(minutes=2),
            last_marked_at=START + timedelta(minutes=2),
        )
    )
    await db.commit()


def record(key: str, **kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "idempotency_key": key,
        "tool": "hermes",
        "model": "gpt-5",
        "usage_date": DAY,
        "tokens": {"input": 1000, "output": 200},
        "session_id": SESSION,
        "unattended": True,
        "started_at": START.isoformat(),
        "ended_at": (START + timedelta(minutes=8)).isoformat(),
        "attribution": {"project_key": "UNAT"},
    }
    values.update(kw)
    return values


async def post(client: AsyncClient, w: World, who: str, *records: dict[str, Any]) -> list[dict[str, Any]]:
    body = {"schema": "specivo.ai-usage.v1", "client": {"name": "unattended-tests", "version": "1"}}
    resp = await client.post(URL, json={**body, "records": list(records)}, headers=w.auth(who))
    assert resp.status_code == 200, resp.text
    results: list[dict[str, Any]] = resp.json()["results"]
    return results


async def entry(db: AsyncSession, entry_id: int) -> AiUsageEntry:
    stmt = select(AiUsageEntry).where(AiUsageEntry.id == entry_id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


def project_only(key: str = "UNAT") -> dict[str, Any]:
    return {"method": "explicit", "project_key": key, "issue_ref": None}


def on(issue: Issue, method: str = "mcp_created") -> dict[str, Any]:
    return {"method": method, "project_key": issue.project_key, "issue_ref": issue.display_key}


# ---------------------------------------------------------------------------
# The rule at ingest
# ---------------------------------------------------------------------------


async def test_observed_shape_lands_on_the_created_issue_and_on_its_agents_tab(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await audit(db_session, row, AuditEvent.ISSUE_LISTED, 1, tool="list_issues", project_key="UNAT")
    await created(db_session, row, w.issues[2])

    (result,) = await post(client, w, "bot", record("k-observed"))

    assert result["status"] == "created"
    assert result["attribution"] == on(w.issues[2])
    stored = await entry(db_session, result["entry_id"])
    assert (stored.project_id, stored.issue_id, stored.attribution_method) == (w.p.id, w.issues[2].id, "mcp_created")

    # The session is worked on the issue (a usage link), so its Agents tab lists it.
    await AgentWorkSessionService().rebuild(db_session, w.users["bot"].id, SESSION)
    await db_session.commit()
    links = (
        (
            await db_session.execute(
                select(AgentWorkSessionIssue)
                .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionIssue.work_session_id)
                .where(AgentWorkSession.user_id == w.users["bot"].id, AgentWorkSessionIssue.issue_id == w.issues[2].id)
            )
        )
        .scalars()
        .all()
    )
    assert [(link.role, link.via_usage) for link in links] == [("worked", True)]
    page = await AgentTimelineService().page(
        db_session, w.users["admin"], w.p, w.issues[2], offset=0, limit=10, with_cost=False
    )
    assert page.total == 1

    # A rebuild again changes nothing, and a replay of the same totals is unchanged.
    await AgentWorkSessionService().rebuild(db_session, w.users["bot"].id, SESSION)
    await db_session.commit()
    (again,) = await post(client, w, "bot", record("k-observed"))
    assert again["status"] == "unchanged"
    assert again["attribution"] == on(w.issues[2])


async def test_without_a_project_hint_the_created_issue_gives_the_project_too(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1])

    (result,) = await post(client, w, "bot", record("k-no-project", attribution={}))

    assert result["attribution"] == on(w.issues[1])


async def test_an_interactive_session_that_creates_an_issue_is_unchanged(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await audit(db_session, row, AuditEvent.AGENT_SESSION_STARTED, 0, platform="cli")
    await created(db_session, row, w.issues[2])

    (result,) = await post(client, w, "bot", record("k-interactive", unattended=False))

    assert result["attribution"] == project_only()


async def test_a_session_the_receiver_saw_start_from_cron_is_unattended(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await audit(db_session, row, AuditEvent.AGENT_SESSION_STARTED, 0, source="hermes", platform="cron")
    await created(db_session, row, w.issues[2])

    # An older reporter that does not send the flag.
    (result,) = await post(client, w, "bot", record("k-cron-platform", unattended=False))

    assert result["attribution"] == on(w.issues[2])


async def test_two_created_issues_change_nothing(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1], minute=3)
    await created(db_session, row, w.issues[2], minute=7)

    (result,) = await post(client, w, "bot", record("k-two"))

    assert result["attribution"] == project_only()


async def test_a_real_mark_wins_and_a_cleared_one_still_counts_as_marked(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w, issue=w.issues[3])
    await mark(db_session, row, w.issues[3])
    await created(db_session, row, w.issues[2])

    (marked,) = await post(client, w, "bot", record("k-marked"))
    assert marked["attribution"] == on(w.issues[3], "mcp_session")

    # The agent cleared its working issue: it did mark one, so the created issue still does not count.
    row.issue_id = None
    await db_session.commit()
    (cleared,) = await post(client, w, "bot", record("k-cleared", model="gpt-5-mini"))
    assert cleared["attribution"] == project_only()


async def test_an_issue_created_by_a_subagent_window_counts_for_the_session(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    root = await window(db_session, w)
    child = await window(db_session, w, external_id="cron-digest-1-child", parent=root)
    await created(db_session, child, w.issues[1])

    (result,) = await post(client, w, "bot", record("k-child"))

    assert result["attribution"] == on(w.issues[1])


async def test_another_accounts_window_with_the_same_id_is_never_read(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    other = await window(db_session, w, user="teammate")
    await created(db_session, other, w.issues[1])

    (result,) = await post(client, w, "bot", record("k-other-account"))

    assert result["attribution"] == project_only()
    # The rule itself reads the asking account's rows only.
    assert await unattended_created_issue(db_session, [w.users["bot"].id], SESSION, unattended=True) is None


async def test_a_created_issue_where_the_usage_cannot_be_logged_is_dropped(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.q_issue)

    (in_project, no_project) = await post(
        client, w, "bot", record("k-elsewhere"), record("k-elsewhere-2", model="gpt-5-mini", attribution={})
    )

    # The record names UNAT: an issue of UNAU is out of scope.
    assert in_project["attribution"] == project_only()
    assert "attribution_dropped" in [warning["code"] for warning in in_project["warnings"]]
    # Without a project: the bot may read UNAU but not log there.
    assert no_project["attribution"]["issue_ref"] is None
    assert "attribution_dropped" in [warning["code"] for warning in no_project["warnings"]]


async def test_a_created_issue_outside_the_keys_projects_is_never_named(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1])

    (result,) = await post(client, w, "bot_limited", record("k-limited", attribution={}))

    # The key reaches UNAU only: UNAT-1 is not used and not named.
    assert result["attribution"]["issue_ref"] is None
    assert "UNAT-1" not in str(result["warnings"])


async def test_an_issue_the_account_can_no_longer_see_is_not_used(db_session: AsyncSession, w: World) -> None:
    # An audit row naming an issue of a project the bot is no member of (UNAV-1).
    row = await window(db_session, w)
    await created(db_session, row, w.r_issue)

    assert await unattended_created_issue(db_session, [w.users["bot"].id], SESSION, unattended=True) is None


async def test_a_replay_after_the_create_refines_the_project_only_entry(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    (first,) = await post(client, w, "bot", record("k-replay"))
    assert first["attribution"] == project_only()

    await created(db_session, row, w.issues[3])
    (second,) = await post(client, w, "bot", record("k-replay", tokens={"input": 1500, "output": 300}))

    assert second["status"] == "updated"
    assert second["attribution"] == on(w.issues[3])


async def test_a_mark_made_after_the_first_push_moves_the_entry_to_the_marked_issue(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1], minute=3)
    (first,) = await post(client, w, "bot", record("k-late-mark"))
    assert first["attribution"] == on(w.issues[1])

    # Later in the run the agent marks another issue (the window now names it).
    row.issue_id = w.issues[3].id
    await db_session.commit()
    await mark(db_session, row, w.issues[3])
    (second,) = await post(client, w, "bot", record("k-late-mark", tokens={"input": 1500, "output": 300}))

    assert second["status"] == "updated"
    assert second["attribution"] == on(w.issues[3], "mcp_session")


async def test_a_second_created_issue_after_the_first_push_sends_the_entry_back_to_its_project(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1], minute=3)
    (first,) = await post(client, w, "bot", record("k-second-create"))
    assert first["attribution"] == on(w.issues[1])

    await created(db_session, row, w.issues[2], minute=7)
    (second,) = await post(client, w, "bot", record("k-second-create", tokens={"input": 1500, "output": 300}))

    assert second["status"] == "updated"
    assert second["attribution"] == project_only()
    stored = await entry(db_session, second["entry_id"])
    assert (stored.issue_id, stored.attribution_method) == (None, "explicit")


async def test_a_time_overlap_issue_does_not_replace_a_created_issue(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1], minute=3)
    (first,) = await post(client, w, "bot", record("k-overlap"))
    assert first["attribution"] == on(w.issues[1])

    # A second create, and another window of the account without a client session id working on UNAT-3
    # at the same time: the overlap is weaker than the run's own ids and does not take the entry.
    await created(db_session, row, w.issues[2], minute=7)
    other = await window(db_session, w, external_id=None, issue=w.issues[3])
    assert other.issue_id == w.issues[3].id
    (second,) = await post(client, w, "bot", record("k-overlap", tokens={"input": 1500, "output": 300}))

    assert second["attribution"] == on(w.issues[1])


async def test_a_subagent_record_counts_the_issue_its_parent_created(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    root = await window(db_session, w)
    await window(db_session, w, external_id="cron-digest-1-child", parent=root)
    await created(db_session, root, w.issues[2])

    (result,) = await post(client, w, "bot", record("k-sub", session_id="cron-digest-1-child"))

    assert result["attribution"] == on(w.issues[2])


async def test_an_attended_record_without_cron_reads_one_audit_query_and_stops(
    db_session: AsyncSession, w: World
) -> None:
    row = await window(db_session, w)
    await created(db_session, row, w.issues[2])
    with recorded_statements(db_session) as statements:
        assert await unattended_created_issue(db_session, [w.users["bot"].id], SESSION, unattended=False) is None
    audit_reads = [sql for sql in statements if "security_audit_logs" in sql]
    assert len(audit_reads) == 1
    assert not any("agent_session_marks" in sql for sql in statements)


# ---------------------------------------------------------------------------
# Entries stored before the rule
# ---------------------------------------------------------------------------


async def test_backfill_attributes_a_stored_entry_once(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    (stored,) = await post(client, w, "bot", record("k-backfill"))
    assert stored["attribution"] == project_only()
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1])

    before = await entry(db_session, stored["entry_id"])
    revision = before.revision
    assert await attribute_entry(db_session, before) == w.issues[1].id
    await db_session.commit()

    after = await entry(db_session, stored["entry_id"])
    assert (after.project_id, after.issue_id, after.attribution_method) == (w.p.id, w.issues[1].id, "mcp_created")
    assert after.revision == revision + 1
    # A second run finds nothing to do.
    assert await attribute_entry(db_session, after) is None
    assert (await entry(db_session, stored["entry_id"])).revision == revision + 1


@pytest.mark.parametrize(("person_status", "private"), [("active", True), ("locked", False)])
async def test_backfill_skips_entries_the_agent_cannot_attribute_for_its_person(
    client: AsyncClient, db_session: AsyncSession, w: World, person_status: str, private: bool
) -> None:
    (stored,) = await post(client, w, "bot", record("k-bf-on-behalf"))
    assert stored["attribution"] == project_only()
    issue = w.issues[1]
    issue.is_private = private
    await created(db_session, await window(db_session, w), issue)

    person = w.users["teammate"]
    person.status = person_status
    w.users["bot"].works_for_id = person.id
    await db_session.commit()
    before = await entry(db_session, stored["entry_id"])
    revision = before.revision

    assert await attribute_entry(db_session, before) is None
    await db_session.commit()
    after = await entry(db_session, stored["entry_id"])
    assert (after.project_id, after.issue_id, after.attribution_method, after.revision) == (
        w.p.id,
        None,
        "explicit",
        revision,
    )


async def test_backfill_leaves_attended_moved_and_other_project_entries_alone(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    attended, moved = await post(
        client,
        w,
        "bot",
        record("k-bf-attended", unattended=False),
        record("k-bf-moved", model="gpt-5-mini"),
    )
    row = await window(db_session, w)
    await created(db_session, row, w.issues[1])

    attended_entry = await entry(db_session, attended["entry_id"])
    assert await attribute_entry(db_session, attended_entry) is None

    moved_entry = await entry(db_session, moved["entry_id"])
    moved_entry.attribution_method = "manual"
    await db_session.commit()
    assert await attribute_entry(db_session, moved_entry) is None

    # An issue in another project than the entry's is not used by the backfill.
    other = await window(db_session, w, external_id="cron-digest-2")
    await created(db_session, other, w.q_issue)
    (elsewhere,) = await post(client, w, "bot", record("k-bf-elsewhere", session_id="cron-digest-2"))
    assert await attribute_entry(db_session, await entry(db_session, elsewhere["entry_id"])) is None


async def test_backfill_run_dry_then_apply_rebuilds_the_session(
    client: AsyncClient, db_session: AsyncSession, w: World, _test_connection: Any
) -> None:
    (stored,) = await post(client, w, "bot", record("k-bf-run"))
    row = await window(db_session, w)
    await created(db_session, row, w.issues[2])

    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncSession]:
        await _test_connection.begin_nested()
        session = AsyncSession(bind=_test_connection, expire_on_commit=False)
        try:
            yield session
        finally:
            await session.close()

    dry = await backfill_unattended_entries(factory, apply=False)  # type: ignore[arg-type]
    assert (dry.attributed, dry.failed) == (1, 0)
    assert (await entry(db_session, stored["entry_id"])).issue_id is None

    applied = await backfill_unattended_entries(factory, apply=True)  # type: ignore[arg-type]
    assert (applied.attributed, applied.failed) == (1, 0)
    after = await entry(db_session, stored["entry_id"])
    assert (after.issue_id, after.attribution_method) == (w.issues[2].id, "mcp_created")
    page = await AgentTimelineService().page(
        db_session, w.users["admin"], w.p, w.issues[2], offset=0, limit=10, with_cost=False
    )
    assert page.total == 1
    audited = (
        (
            await db_session.execute(
                select(SecurityAuditLog).where(
                    SecurityAuditLog.event_type == AuditEvent.AI_USAGE_UPDATED_BY_OTHER.value,
                    SecurityAuditLog.resource_id == after.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert [a.details["source"] for a in audited] == ["attribute_unattended_usage"]

    again = await backfill_unattended_entries(factory, apply=True)  # type: ignore[arg-type]
    assert again.attributed == 0
