"""Migration 0106: deleting the person an agent works for is refused instead of making the agent autonomous.

Seeded at 0105 with a person and a service account that works for them. After
the upgrade the foreign key is ``NO ACTION``: deleting the person alone fails
and keeps ``works_for_id``; deleting the person and the agent in one statement
works. The downgrade restores ``SET NULL`` (deleting the person clears the
agent's ``works_for_id``), and upgrading again gives ``NO ACTION`` back.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way. Rows it inserts are committed for real
and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PERSON = "m106_person"
_BOT = "m106_bot"


def _alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _execute(sql: str, **params) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _cleanup() -> None:
    await _execute("DELETE FROM users WHERE login IN (:a, :b)", a=_PERSON, b=_BOT)


async def _seed() -> None:
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'm106-person@example.com', 'Person')",
        login=_PERSON,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name, is_service_account, works_for_id) "
        "SELECT :bot, 'm106-bot@example.com', 'Bot', true, id FROM users WHERE login = :person",
        bot=_BOT,
        person=_PERSON,
    )


async def _on_delete() -> str:
    [(action,)] = await _execute(
        "SELECT confdeltype::text FROM pg_constraint "
        "WHERE conname = 'fk_users_works_for_id' AND conrelid = 'users'::regclass"
    )
    return str(action)


async def _works_for() -> list:
    return await _execute(
        "SELECT b.works_for_id = p.id FROM users b LEFT JOIN users p ON p.login = :person WHERE b.login = :bot",
        person=_PERSON,
        bot=_BOT,
    )


async def test_deleting_an_agents_person_is_refused_and_the_downgrade_restores_set_null() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0105")
        assert await _on_delete() == "n"  # SET NULL
        await _seed()

        _alembic("upgrade", "0106")
        assert await _on_delete() == "a"  # NO ACTION
        with pytest.raises(IntegrityError):
            await _execute("DELETE FROM users WHERE login = :login", login=_PERSON)
        assert await _works_for() == [(True,)]
        # The agent and its person together, in one statement: allowed.
        await _execute("DELETE FROM users WHERE login IN (:a, :b)", a=_PERSON, b=_BOT)
        assert await _execute("SELECT id FROM users WHERE login IN (:a, :b)", a=_PERSON, b=_BOT) == []

        await _seed()
        _alembic("downgrade", "0105")
        assert await _on_delete() == "n"
        await _execute("DELETE FROM users WHERE login = :login", login=_PERSON)
        [(works_for_id,)] = await _execute("SELECT works_for_id FROM users WHERE login = :bot", bot=_BOT)
        assert works_for_id is None

        _alembic("upgrade", "0106")
        assert await _on_delete() == "a"
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
