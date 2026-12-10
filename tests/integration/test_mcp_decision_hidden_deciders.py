"""``specivo_decisions`` update keeps the deciders the caller, or the person an agent acts for, may not see.

The world of ``test_decision_hidden_deciders`` under its own prefix: the
stranger decided ``by_person`` with "Nok Sriwan" before them; ``recorder``
(and so ``agent_for_recorder``) may not see the stranger.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.knowledge import specivo_decisions
from specivo.models.decision import DecisionDecider
from tests.integration.mcp_meeting_world import call, use_test_session  # noqa: F401
from tests.integration.test_provenance_names_directory import build_setup, restrict_recorder

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.mark.parametrize("who", ["recorder", "agent_for_recorder", "admin"])
async def test_an_update_keeps_hidden_deciders_unless_the_caller_sees_them(db_session: AsyncSession, who: str) -> None:
    setup = await build_setup(db_session, "DKM")
    w, decision, stranger = setup.world, setup.by_person, setup.stranger
    stored = await db_session.scalar(select(DecisionDecider).where(DecisionDecider.decision_id == decision.id))
    assert stored is not None
    stored.position = 1
    db_session.add(DecisionDecider(decision_id=decision.id, name="Nok Sriwan", position=0))
    await db_session.commit()
    await restrict_recorder(db_session, w)

    out = await call(
        w,
        who,
        specivo_decisions,
        project_key=w.prefix,
        op="update",
        number=decision.number,
        lock_version=decision.lock_version,
        deciders=["Board of advisers"],
    )
    rows = await db_session.execute(
        select(DecisionDecider.user_id, DecisionDecider.name)
        .where(DecisionDecider.decision_id == decision.id)
        .order_by(DecisionDecider.position)
    )
    stored_now = [(user_id, name) for user_id, name in rows]
    if who == "admin":
        assert stored_now == [(None, "Board of advisers")]
        assert "Deciders: Board of advisers\n" in out
    else:
        assert stored_now == [(None, "Board of advisers"), (stranger.id, None)]
        assert "Deciders: Board of advisers, a person" in out
        assert "dkm_stranger" not in out
