"""A long agent session for tests: one client session with many subagents, one after another, each with one step.

Reporter data (usage entries and work activity) and MCP steps on one declared
connection, turned into the read model by the same rebuild the background task runs.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

#: Issues the subagents work on: more than the five suggestions an issue filter shows.
ISSUES = 7


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def seed_long_session(db: Any, prefix: str, subagents: int = 100) -> dict[str, Any]:
    """One client session of the agent with *subagents* subagents, one after another, each with one step.

    Over one declared MCP connection: the main thread lists issues, then each subagent works on
    one of the issues (round robin) and updates it. Returns the project key, the main row's id
    and the world (``TreeWorld``).
    """
    from sqlalchemy import select

    from specivo.core.utils import utcnow
    from specivo.models.agent_session import AgentSession
    from specivo.models.agent_work_activity import AgentWorkActivity
    from specivo.models.agent_work_session import AgentWorkSession
    from specivo.models.ai_usage_entry import AiUsageEntry
    from specivo.services.agent_work_session_service import AgentWorkSessionService
    from specivo.services.api_key_service import ApiKeyService
    from specivo.services.security_audit_service import bounded_log
    from tests.integration.agent_tree_world import build_tree_world

    w = await build_tree_world(db, prefix, issues=ISSUES + 1)
    now = utcnow().replace(microsecond=0)
    span = 3 * subagents + 20
    external = f"{prefix.lower()}-long"

    def ago(minutes: float) -> datetime:
        return now - timedelta(minutes=minutes)

    key, _raw = await ApiKeyService().create_key(session=db, user_id=w.agent.id, name=f"{prefix.lower()}-long")
    window = AgentSession(
        api_key_id=key.id,
        user_id=w.agent.id,
        client_type="mcp",
        client_name="claude-code",
        client_version="2.1.0",
        connection_hash=hashlib.sha256(external.encode()).hexdigest(),
        external_session_id=external,
        started_at=ago(span),
        last_activity_at=ago(1),
        tool_call_count=subagents + 1,
    )
    db.add(window)
    await db.flush()
    day = now.date()
    entries = [
        AiUsageEntry(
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
            started_at=ago(span),
            ended_at=ago(1),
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
        )
        for issue in w.issues[:ISSUES]
    ]
    db.add_all(entries)
    await db.flush()

    def activity(entry: AiUsageEntry, thread: str | None, start: float, end: float, agent_type: str | None):
        kind = "subagent" if thread else "main"
        return AgentWorkActivity(
            user_id=entry.user_id,
            reporter_user_id=entry.reporter_user_id,
            idempotency_key=hashlib.sha256(f"{entry.id}|{thread}|{kind}".encode()).hexdigest(),
            usage_entry_id=entry.id,
            tool_slug=entry.tool_slug,
            external_session_id=external,
            thread=thread or "m",
            thread_kind=kind,
            usage_date=entry.usage_date,
            level="names" if agent_type else "counts",
            activity_version=1,
            categories={"mcp": {"count": 1, "seconds": 30}},
            timeline=[[_iso(ago(start)), _iso(ago(end)), "mcp"]],
            details={"agent_type": agent_type} if agent_type else {},
            files_changed=0,
        )

    def step(minutes: float, tool: str, issue_ref: str | None = None) -> None:
        details: dict[str, Any] = {"tool": tool, "source": "mcp"}
        if issue_ref:
            details["issue_ref"] = issue_ref
        db.add(
            bounded_log(
                {
                    "event_type": "resource_access",
                    "user_id": w.agent.id,
                    "project_id": w.p.id,
                    "agent_session_id": window.id,
                    "details": details,
                    "created_at": ago(minutes),
                }
            )
        )

    rows = [activity(entries[0], None, span, span - 10, None)]
    step(span - 5, "list_issues")
    types = ("code-reviewer", "test-writer", "doc-writer", "explorer")
    for n in range(subagents):
        start = span - 15 - 3 * n
        entry = entries[n % ISSUES]
        thread = hashlib.sha256(f"{prefix}-thread-{n}".encode()).hexdigest()[:32]
        rows.append(activity(entry, thread, start, start - 2, types[n % len(types)]))
        step(start - 1, "update_issue", w.issues[n % ISSUES].display_key)
    db.add_all(rows)
    await db.flush()
    await AgentWorkSessionService().rebuild(db, w.agent.id, external)
    await db.commit()
    main = (
        await db.execute(
            select(AgentWorkSession).where(
                AgentWorkSession.user_id == w.agent.id,
                AgentWorkSession.external_session_id == external,
                AgentWorkSession.thread.is_(None),
            )
        )
    ).scalar_one()
    return {"key": w.p.key, "main": main.id, "issue": w.issues[3].display_key, "world": w}
