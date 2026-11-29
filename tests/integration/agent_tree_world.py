"""Agent session trees for the list and session page tests: client sessions with subagents on many issues.

Not a test module: the service, web and query count tests build it under their
own key prefix, so modules running on different workers never share unique keys.

- Project ``<prefix>P`` (private) with issues ``issues[0..n-1]``; the last
  one is private (``secret``). ``<prefix>Q``, another project with one issue.
- Accounts: ``manager`` (every permission, sees every issue and all AI usage),
  ``lead`` (``manage_project`` and ``view_ai_usage`` with default issue
  visibility: no private issues of others), ``member`` (``view_issues`` only),
  ``agent`` (a service account, every permission in P and Q).
- :func:`client_session` writes one client session of the agent: a usage
  entry per issue it names, a main-thread activity row on the main issues and
  one activity row per subagent on its issue, then rebuilds the read model as
  the rebuild task would.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import AgentWorkSession
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.agent_work_session_service import AgentWorkSessionService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory


@dataclass
class TreeWorld:
    prefix: str
    p: Project
    q: Project
    issues: list[Issue]
    q_issue: Issue
    manager: User
    lead: User
    member: User
    agent: User
    lookups: tuple = ()

    @property
    def secret(self) -> Issue:
        return self.issues[-1]


@dataclass
class Built:
    """A built client session: its main row and its subagent rows by thread."""

    main: AgentWorkSession
    subagents: dict[str, AgentWorkSession] = field(default_factory=dict)
    entries: dict[int, AiUsageEntry] = field(default_factory=dict)


async def _project(db: AsyncSession, key: str) -> Project:
    project = ProjectFactory.build(key=key, identifier=key.lower(), name=f"Project {key}", is_public=False)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    await db.flush()
    return project


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def add_issue(db: AsyncSession, w: TreeWorld, project: Project, subject: str, **kw: object) -> Issue:
    tracker, status, priority = w.lookups
    seq = (
        await db.execute(
            select(func.coalesce(func.max(Issue.sequence_number), 0)).where(Issue.project_id == project.id)
        )
    ).scalar_one()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=seq + 1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=w.manager.id,
        assigned_to_id=None,
        subject=subject,
        **kw,
    )
    db.add(issue)
    project.issue_sequence = seq + 1
    await db.flush()
    return issue


async def build_tree_world(db: AsyncSession, prefix: str, issues: int = 4) -> TreeWorld:
    """Projects, accounts and *issues* issues of P (the last one private) under *prefix*."""
    low = prefix.lower()
    manager = UserFactory.build(login=f"{low}_manager", status="active")
    lead = UserFactory.build(login=f"{low}_lead", status="active")
    member = UserFactory.build(login=f"{low}_member", status="active")
    agent = ServiceAccountFactory.build(login=f"{low}_agent", status="active", display_name=f"{prefix} Robot")
    db.add_all([manager, lead, member, agent])
    await db.flush()
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()
    all_role = Role(
        name=f"{prefix} Manager", permissions=["*"], builtin=0, issues_visibility="all", ai_usage_visibility="all"
    )
    lead_role = Role(
        name=f"{prefix} Lead",
        permissions=["view_issues", "manage_project", "view_ai_usage"],
        builtin=0,
        issues_visibility="default",
        ai_usage_visibility="all",
    )
    viewer = Role(name=f"{prefix} Viewer", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db.add_all([all_role, lead_role, viewer])
    await db.flush()
    p = await _project(db, f"{prefix}P")
    q = await _project(db, f"{prefix}Q")
    for user, role in ((manager, all_role), (lead, lead_role), (member, viewer), (agent, all_role)):
        await _join(db, user, p, role)
    await _join(db, agent, q, all_role)
    w = TreeWorld(prefix, p, q, [], None, manager, lead, member, agent, (tracker, status, priority))  # type: ignore[arg-type]
    for n in range(issues):
        w.issues.append(await add_issue(db, w, p, f"{prefix} otter {n}", is_private=n == issues - 1))
    w.q_issue = await add_issue(db, w, q, f"{prefix} far otter")
    await db.commit()
    clear_role_cache(db)
    return w


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _entry(w: TreeWorld, issue: Issue, external: str, *, ago: int, parent: str | None) -> AiUsageEntry:
    now = utcnow().replace(microsecond=0)
    day = now.date()
    return AiUsageEntry(
        project_id=issue.project_id,
        issue_id=issue.id,
        user_id=w.agent.id,
        reporter_user_id=w.agent.id,
        source="manual",
        attribution_method="explicit",
        tool_slug="claude-code",
        provider="testlab",
        model="lab-model-1",
        usage_date=day,
        started_at=now - timedelta(minutes=ago + 30),
        ended_at=now - timedelta(minutes=ago),
        request_count=1,
        input=1000,
        output=100,
        cost_type="api",
        priced_at=datetime(day.year, day.month, day.day, tzinfo=UTC),
        marginal_amount=Decimal("0.25"),
        marginal_currency="USD",
        api_equivalent_amount=Decimal("0.25"),
        api_equivalent_currency="USD",
        cost_basis="calculated",
        external_session_id=external,
        parent_session_id=parent,
    )


def _activity(entry: AiUsageEntry, thread: str | None, kind: str, *, ago: int, minutes: int, agent_type: str | None):
    now = utcnow().replace(microsecond=0)
    start, end = now - timedelta(minutes=ago + minutes), now - timedelta(minutes=ago)
    return AgentWorkActivity(
        user_id=entry.user_id,
        reporter_user_id=entry.reporter_user_id,
        idempotency_key=hashlib.sha256(f"{entry.id}|{thread}|{kind}".encode()).hexdigest(),
        usage_entry_id=entry.id,
        tool_slug=entry.tool_slug,
        external_session_id=entry.external_session_id,
        thread=thread,
        thread_kind=kind,
        usage_date=entry.usage_date,
        level="names" if agent_type else "counts",
        activity_version=1,
        categories={"edit": {"count": 3, "seconds": minutes * 30}, "test": {"count": 1, "seconds": 10}},
        timeline=[[_iso(start), _iso(end), "edit"]],
        details={"agent_type": agent_type} if agent_type else {},
        files_changed=2,
        test_runs=1,
    )


async def client_session(
    db: AsyncSession,
    w: TreeWorld,
    external: str,
    *,
    main_issues: list[Issue],
    subagents: list[tuple[str, Issue]] = (),  # type: ignore[assignment]
    ago: int = 5,
    parent: str | None = None,
    agent_type: str = "otter-reviewer",
    thread_fields: dict[str, dict[str, object]] | None = None,
) -> Built:
    """One client session of the agent with *subagents* ``(thread, issue)``; the read model rebuilt.

    The main thread worked on *main_issues*; each subagent ran for ``n + 1``
    minutes (``n`` its position), most recently the first. *thread_fields*
    sets the optional record fields (``active_seconds``, ``parent_thread``,
    ``thread_usage``) of a subagent's row by thread.
    """
    entries: dict[int, AiUsageEntry] = {}
    for issue in [*main_issues, *(issue for _t, issue in subagents)]:
        if issue.id not in entries:
            entries[issue.id] = _entry(w, issue, external, ago=ago, parent=parent)
    db.add_all(entries.values())
    await db.flush()
    rows = [_activity(entries[issue.id], None, "main", ago=ago, minutes=3, agent_type=None) for issue in main_issues]
    rows += [
        _activity(entries[issue.id], thread, "subagent", ago=ago + n, minutes=n + 1, agent_type=agent_type)
        for n, (thread, issue) in enumerate(subagents)
    ]
    for row in rows:
        for name, value in (thread_fields or {}).get(row.thread or "", {}).items():
            setattr(row, name, value)
    db.add_all(rows)
    await db.flush()
    await AgentWorkSessionService().rebuild(db, w.agent.id, external)
    await db.commit()
    found = (
        await db.execute(
            select(AgentWorkSession)
            .where(AgentWorkSession.user_id == w.agent.id, AgentWorkSession.external_session_id == external)
            .execution_options(populate_existing=True)
        )
    ).scalars()
    built: Built | None = None
    subs: dict[str, AgentWorkSession] = {}
    for row in found:
        if row.thread is None:
            built = Built(main=row)
        else:
            subs[row.thread] = row
    assert built is not None, external
    built.subagents = subs
    built.entries = entries
    return built


def thread_id(n: int) -> str:
    """A subagent thread hash of the reporter's shape."""
    return hashlib.sha256(f"thread-{n}".encode()).hexdigest()[:32]


def usage_item(model: str = "lab-model-1", requests: int = 1, **tokens: int) -> dict[str, object]:
    """One ``thread_usage`` item as the ingest stores it (every token class present)."""
    classes = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read", "reasoning")
    return {"model": model, "requests": requests, "tokens": {c: tokens.get(c, 0) for c in classes}}
