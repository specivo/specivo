"""Advisory locks keyed by an entity id take the two-key form, each in a namespace of its own.

A bare id in the single-key space waits on any other feature that locks the
same number: the journal lock of issue 42 held up the tree lock of issue 42
(and the agent session tree lock of a user whose name hashed to 42). Each is
read back from ``pg_locks``: ``classid`` is the namespace, ``objid`` the id,
``objsubid = 2`` the two-key form.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.lock_namespaces import LockNamespace
from specivo.services.agent_work_session_service import lock_account_tree
from specivo.services.journal_service import JournalService
from specivo.services.nested_set_service import NestedSetService

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ID = 987_654


async def _held(db: AsyncSession) -> set[tuple[int, int, int]]:
    rows = await db.execute(
        text(
            "SELECT classid::int, objid::bigint, objsubid FROM pg_locks"
            " WHERE locktype = 'advisory' AND pid = pg_backend_pid() AND granted"
        )
    )
    return {(int(c), int(o), int(s)) for c, o, s in rows.all()}


async def test_the_journal_lock_is_in_its_own_namespace(db_session: AsyncSession) -> None:
    await JournalService().lock_issue(db_session, ID)
    held = await _held(db_session)
    assert (int(LockNamespace.JOURNAL_ISSUE), ID, 2) in held
    # Nothing in the single-key space under the bare id.
    assert not any(objid == ID and sub == 1 for _c, objid, sub in held)


async def test_the_journal_lock_and_the_tree_lock_of_one_id_are_two_locks(db_session: AsyncSession) -> None:
    await JournalService().lock_issue(db_session, ID)
    await NestedSetService()._lock_tree(db_session, ID)
    held = await _held(db_session)
    assert {(int(LockNamespace.JOURNAL_ISSUE), ID, 2), (int(LockNamespace.ISSUE_TREE), ID, 2)} <= held


async def test_the_agent_session_tree_lock_is_keyed_by_the_user_id(db_session: AsyncSession) -> None:
    await lock_account_tree(db_session, ID)
    assert (int(LockNamespace.AGENT_WORK_SESSION_ACCOUNT), ID, 2) in await _held(db_session)
