"""Session trees on one issue for the issue Agents tab tests: members on the issue, others, steps and cost.

Not a test module: the service, web and REST tests build it under their own
key prefix, so modules running on different workers never share unique keys.

On top of :func:`build_tree_world` (issues ``a``, ``b``, ``c``, ``secret``):
``c`` and ``secret`` (private) are sub-issues of ``a``.

- ``big``: a client session whose main thread worked on ``a`` and ``b``, with
  subagents ``s0`` and ``s1`` on ``a``, ``s2`` on ``b``, ``s3`` on ``secret``
  and ``s4`` on ``c``. Its connection (a window that declared the client
  session id) has steps naming ``a``, ``b``, no issue, ``a`` and ``secret``
  together, ``c``, and one in project Q.
- ``other``: a client session whose main thread worked on ``b`` only, with a
  ``touched`` link to ``a`` (steps only).
- ``hidden_parent``: a client session whose main thread worked on ``secret``
  only, with a subagent ``h0`` on ``a``: to the lead (no private issues) its
  root is a stub.
- ``conn``: a "connection only" session: a window without a client session
  id that marked ``a``, with one step naming ``a``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import AgentWorkSession, AgentWorkSessionIssue
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.services.agent_work_session_service import AgentWorkSessionService
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import bounded_log
from tests.integration.agent_tree_world import Built, TreeWorld, build_tree_world, client_session, thread_id


@dataclass
class IssueAgentsWorld:
    tw: TreeWorld
    big: Built
    other: Built
    hidden_parent: Built
    conn: AgentWorkSession
    big_window: AgentSession
    conn_window: AgentSession

    @property
    def a(self) -> Issue:
        return self.tw.issues[0]

    @property
    def b(self) -> Issue:
        return self.tw.issues[1]

    @property
    def c(self) -> Issue:
        return self.tw.issues[2]

    @property
    def secret(self) -> Issue:
        return self.tw.secret

    def sub(self, n: int) -> AgentWorkSession:
        return self.big.subagents[thread_id(n)]


def step(db: AsyncSession, window: AgentSession, project: Project | None, tool: str, minutes: int, **details: Any):
    """One MCP audit row of *window*, *minutes* ago."""
    db.add(
        bounded_log(
            {
                "event_type": "issue_updated",
                "user_id": window.user_id,
                "project_id": project.id if project else None,
                "agent_session_id": window.id,
                "details": {"tool": tool, "source": "mcp", **details},
                "created_at": utcnow() - timedelta(minutes=minutes),
            }
        )
    )


async def window(db: AsyncSession, tw: TreeWorld, external: str | None, name: str) -> AgentSession:
    """An MCP connection window of the agent (over an API key of its own), declaring *external* when set."""
    from specivo.services.api_key_service import ApiKeyService

    key, _raw = await ApiKeyService().create_key(session=db, user_id=tw.agent.id, name=f"{name}-key")
    now = utcnow()
    row = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        client_name=name,
        client_version="1.0",
        external_session_id=external,
        started_at=now - timedelta(hours=1),
        last_activity_at=now - timedelta(minutes=1),
    )
    db.add(row)
    await db.flush()
    return row


async def build_issue_agents_world(db: AsyncSession, prefix: str) -> IssueAgentsWorld:
    tw = await build_tree_world(db, prefix, issues=4)
    a, b, c, secret = tw.issues
    c.parent_id = a.id
    secret.parent_id = a.id
    low = prefix.lower()

    big_window = await window(db, tw, f"{low}-big", "otter-cli")
    step(db, big_window, tw.p, "update_a", 30, issue_ref=a.display_key)
    step(db, big_window, tw.p, "update_b", 29, issue_ref=b.display_key)
    step(db, big_window, tw.p, "whoami_like", 28)
    step(db, big_window, tw.p, "link_a_secret", 27, issue_ref=a.display_key, issue_to_key=secret.display_key)
    step(db, big_window, tw.p, "update_c", 26, issue_ref=c.display_key)
    step(db, big_window, tw.q, "far_tool", 25, issue_ref=a.display_key)
    await db.flush()
    big = await client_session(
        db,
        tw,
        f"{low}-big",
        main_issues=[a, b],
        subagents=[(thread_id(0), a), (thread_id(1), a), (thread_id(2), b), (thread_id(3), secret), (thread_id(4), c)],
    )
    other = await client_session(db, tw, f"{low}-other", main_issues=[b], ago=40)
    now = utcnow()
    db.add(
        AgentWorkSessionIssue(
            work_session_id=other.main.id,
            root_id=other.main.root_id,
            project_id=tw.p.id,
            issue_id=a.id,
            role="touched",
            step_count=1,
            first_at=now - timedelta(minutes=45),
            last_at=now - timedelta(minutes=44),
        )
    )
    hidden_parent = await client_session(
        db, tw, f"{low}-hidden", main_issues=[secret], subagents=[(thread_id(10), a)], ago=60, agent_type="otter-scout"
    )

    conn_window = await window(db, tw, None, "conn-cli")
    svc = AgentWorkSessionService()
    await svc.open_connection_row(db, conn_window)
    await db.flush()
    await svc.record_mark(db, conn_window.id, a, at=now - timedelta(minutes=20))
    step(db, conn_window, tw.p, "conn_update_a", 19, issue_ref=a.display_key)
    await db.commit()
    conn = (
        await db.execute(
            AgentWorkSession.__table__.select().where(AgentWorkSession.origin_session_id == conn_window.id)
        )
    ).one()
    conn_row = await db.get(AgentWorkSession, conn.id)
    assert conn_row is not None
    clear_role_cache(db)
    return IssueAgentsWorld(tw, big, other, hidden_parent, conn_row, big_window, conn_window)
