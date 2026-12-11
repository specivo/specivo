"""Migration 0138: files and time entries record the person an agent worked for; commit time gets its own source.

Seeded at 0137: an agent working for a person, an issue with a file the agent
added in a history entry written on behalf of the person, a comment the agent
wrote for the person with a file, a file of the person's own and one the
agent added while it worked for nobody. The upgrade records the person on
the agent's two files only. After it a time entry may say ``commit``; the
downgrade turns it back into ``manual`` and drops the columns.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head, even when an assertion fails half-way. Rows it inserts are committed
for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "MOBF"
_NAME = "M138"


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


async def _execute(sql: str, **params: object) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _one(sql: str, **params: object) -> int:
    [(value,)] = await _execute(sql, **params)
    return int(value)


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM attachments WHERE disk_filename LIKE 'm138-%'")
    await _execute("DELETE FROM users WHERE login IN ('m138_person', 'm138_agent')")
    for table in ("trackers", "issue_statuses", "issue_priorities", "time_entry_activities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)


async def _file(name: str, container: str, container_id: int, author: int) -> int:
    return await _one(
        "INSERT INTO attachments (container_type, container_id, filename, disk_filename, filesize, author_id)"
        " VALUES (:c, :cid, :f, :d, 1, :a) RETURNING id",
        c=container,
        cid=container_id,
        f=f"{name}.pdf",
        d=f"m138-{name}.pdf",
        a=author,
    )


async def _seed() -> dict[str, int]:
    person = await _one(
        "INSERT INTO users (login, email, display_name) VALUES ('m138_person', 'm138p@example.com', 'P') RETURNING id"
    )
    agent = await _one(
        "INSERT INTO users (login, email, display_name, is_service_account, works_for_id)"
        " VALUES ('m138_agent', 'm138a@example.com', 'A', true, :p) RETURNING id",
        p=person,
    )
    status = await _one("INSERT INTO issue_statuses (name) VALUES (:n) RETURNING id", n=_NAME)
    tracker = await _one("INSERT INTO trackers (name) VALUES (:n) RETURNING id", n=_NAME)
    priority = await _one("INSERT INTO issue_priorities (name) VALUES (:n) RETURNING id", n=_NAME)
    activity = await _one("INSERT INTO time_entry_activities (name, position) VALUES (:n, 1) RETURNING id", n=_NAME)
    project = await _one(
        "INSERT INTO projects (name, identifier, key, path) VALUES ('M138', 'm138', :key, 'x') RETURNING id", key=_KEY
    )
    issue = await _one(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
        " author_id, subject, lock_version) VALUES (:p, :key, 1, :t, :s, :pr, :u, 'M138 issue', 0) RETURNING id",
        p=project,
        key=_KEY,
        t=tracker,
        s=status,
        pr=priority,
        u=person,
    )
    history_file = await _file("history", "Issue", issue, agent)
    own_file = await _file("own", "Issue", issue, person)
    alone_file = await _file("alone", "Issue", issue, agent)
    for seq, (user, on_behalf, file_id) in enumerate(
        ((agent, person, history_file), (person, None, own_file), (agent, None, alone_file)), start=1
    ):
        journal = await _one(
            "INSERT INTO journals (issue_id, project_id, user_id, sequence, on_behalf_of_id)"
            " VALUES (:i, :p, :u, :seq, :o) RETURNING id",
            i=issue,
            p=project,
            u=user,
            seq=seq,
            o=on_behalf,
        )
        await _execute(
            "INSERT INTO journal_details (journal_id, property, prop_key, new_value)"
            " VALUES (:j, 'attachment', :k, 'f.pdf')",
            j=journal,
            k=str(file_id),
        )
    comment = await _one(
        "INSERT INTO journals (issue_id, project_id, user_id, sequence, notes, on_behalf_of_id)"
        " VALUES (:i, :p, :u, 4, 'Done', :o) RETURNING id",
        i=issue,
        p=project,
        u=agent,
        o=person,
    )
    comment_file = await _file("comment", "Journal", comment, agent)
    entry = await _one(
        "INSERT INTO time_entries (project_id, issue_id, user_id, activity_id, hours, spent_on)"
        " VALUES (:p, :i, :u, :a, 1, current_date) RETURNING id",
        p=project,
        i=issue,
        u=person,
        a=activity,
    )
    return {
        "person": person,
        "history": history_file,
        "own": own_file,
        "alone": alone_file,
        "comment": comment_file,
        "entry": entry,
    }


async def _columns(table: str) -> set[str]:
    rows = await _execute("SELECT column_name FROM information_schema.columns WHERE table_name = :t", t=table)
    return {row[0] for row in rows}


async def test_upgrade_records_the_person_on_agent_files_and_downgrade_restores_the_schema() -> None:
    await _cleanup()
    _alembic("downgrade", "0137")
    try:
        ids = await _seed()
        _alembic("upgrade", "0138")

        rows = await _execute(
            "SELECT id, on_behalf_of_id FROM attachments WHERE id IN (:a, :b, :c, :d)",
            a=ids["history"],
            b=ids["own"],
            c=ids["alone"],
            d=ids["comment"],
        )
        recorded = dict(rows)
        assert recorded == {
            ids["history"]: ids["person"],
            ids["comment"]: ids["person"],
            ids["own"]: None,
            ids["alone"]: None,
        }
        await _execute("UPDATE time_entries SET source = 'commit' WHERE id = :e", e=ids["entry"])

        _alembic("downgrade", "0137")
        assert "on_behalf_of_id" not in await _columns("attachments")
        assert "on_behalf_of_id" not in await _columns("time_entries")
        assert await _execute("SELECT source FROM time_entries WHERE id = :e", e=ids["entry"]) == [("manual",)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
