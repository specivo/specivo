"""A comment added with ``specivo_add_comment`` notifies like one added over REST.

Uses the world of ``test_notification_comment_paths``: the watchers, the
assignee and the mentioned users get one row each, never the agent, never
someone who cannot see the issue.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import tools
from tests.factories.user import ServiceAccountFactory
from tests.integration.test_notification_comment_paths import (  # noqa: F401  (fixture)
    EXPECTED_FOR_A_COMMENT,
    World,
    ncp,
    rows_by_name,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


async def test_an_mcp_comment_notifies_watchers_the_assignee_and_mentioned_users_once(
    db_session: AsyncSession,
    ncp: World,  # noqa: F811
) -> None:
    text = await tools._add_comment(
        db_session, ncp.users["commenter"], ncp.issue.display_key, "NCP by MCP for @ncp_mentioned @ncp_outsider"
    )
    assert text.startswith("Added comment")

    assert await rows_by_name(db_session, ncp) == EXPECTED_FOR_A_COMMENT


async def test_an_agent_comment_reaches_people_unless_they_turned_agent_activity_off(
    db_session: AsyncSession,
    ncp: World,  # noqa: F811
) -> None:
    from specivo.models.member import Member, MemberRole
    from specivo.models.role import Role
    from specivo.services.permission_service import clear_role_cache

    agent = ServiceAccountFactory.build(login="ncp_agent", status="active")
    db_session.add(agent)
    await db_session.flush()
    role = Role(name="NCP Agent", permissions=["view_issues", "add_issue_notes"], builtin=0, issues_visibility="all")
    db_session.add(role)
    await db_session.flush()
    member = Member(project_id=ncp.project.id, user_id=agent.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    ncp.users["watcher"].preferences = {"notifications": {"agent_activity": "important"}}
    await db_session.commit()
    clear_role_cache(db_session)

    await tools._add_comment(db_session, agent, ncp.issue.display_key, "NCP agent progress for @ncp_mentioned")

    # The watcher wants only direct requests from agents; the agent itself is the actor.
    assert await rows_by_name(db_session, ncp) == {"assignee": ("comment", 1), "mentioned": ("mention", 1)}
