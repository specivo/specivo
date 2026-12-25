"""The meetings and conversations revisions (0103 to 0112): transcript tables in ``conv`` from the start.

- From an empty database, one revision at a time: no step creates a
  transcript table in ``public``, and every step changes one schema only
  (``public`` or ``conv``, never both). At head the ``conv`` tables are there.
- From the last released revision (0102, v0.17.0) on the test database: up to
  0112 one revision at a time, where a meeting with passages, a redaction and
  passage links is seeded as that revision stores them; up to head (0133
  moves the links into excerpts, 0134 switches meeting speakers off, 0137
  adds the purge), the redaction purged; down to 0112 (each link back on its
  passages, the project's setting restored, the purged text still gone); down
  to 0102 (schema ``conv`` and the meeting tables are gone), and up again.
  Then a meeting with passages, mapped speakers, split and merge history, a
  redaction and passage links, made afterwards, reads correctly through the
  API.
- 0105 keeps a passage's kind equal to its conversation's and a meeting
  passage in order; 0111 down keeps only the placeholder; 0112 down drops the
  links and keeps the passages.

Runs Alembic in a subprocess (``serial``). Every test ends at head, even when
an assertion fails half-way; rows it commits are deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo.conversations.ids import uuid7_at
from tests.integration.conversation_helpers import SECRET, full_transcript
from tests.integration.meeting_world import build_world, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LAST_RELEASED = "0102"
_STEPS = ("0103", "0104", "0105", "0106", "0107", "0108", "0109", "0110", "0111", "0112")
_OLD_TABLES = ("passages", "meeting_speakers", "passage_revisions", "passage_redactions", "passage_revision_originals")
_CONV_TABLES = {
    "conversations",
    "conversation_members",
    "project_counters",
    "threads",
    "message_keys",
    "speakers",
    "passages",
    "passage_revisions",
    "passage_redactions",
    "passage_revision_originals",
}
_KEY = "MCV"


def _alembic(*args: str, url: str | None = None) -> None:
    env = os.environ.copy()
    if url is not None:
        env["DATABASE_URL"] = url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=_REPO_ROOT, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _execute(sql: str, url: str | None = None, **params: object) -> list:
    engine = create_async_engine(url or os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _shape(url: str | None = None) -> dict[str, set[str]]:
    """Per schema, its tables (no partitions) with their columns and constraint names: what a revision changes."""
    rows = await _execute(
        "SELECT n.nspname, c.relname || '.' || coalesce(a.attname, '') FROM pg_class c"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped"
        " WHERE n.nspname IN ('public', 'conv') AND c.relkind IN ('r', 'p', 'i') AND NOT c.relispartition"
        " UNION SELECT n.nspname, 'constraint ' || co.conname FROM pg_constraint co"
        " JOIN pg_namespace n ON n.oid = co.connamespace WHERE n.nspname IN ('public', 'conv') AND co.conparentid = 0",
        url,
    )
    shape: dict[str, set[str]] = {"public": set(), "conv": set()}
    for schema, item in rows:
        shape[schema].add(item)
    return shape


async def _old_tables_in_public(url: str | None = None) -> list[str]:
    rows = await _execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(:names)",
        url,
        names=list(_OLD_TABLES),
    )
    return sorted(r[0] for r in rows)


async def _conv_tables(url: str | None = None) -> set[str]:
    rows = await _execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'conv' AND c.relkind IN ('r', 'p') AND NOT c.relispartition",
        url,
    )
    return {r[0] for r in rows}


async def _schema_exists(name: str, url: str | None = None) -> bool:
    return bool(await _execute("SELECT 1 FROM pg_namespace WHERE nspname = :n", url, n=name))


# ---------------------------------------------------------------------------
# The chain, one revision at a time
# ---------------------------------------------------------------------------


async def test_from_an_empty_database_each_step_touches_one_schema_and_none_makes_an_old_table() -> None:
    main = make_url(os.environ["DATABASE_URL"])
    name = f"specivo_chain_{uuid.uuid4().hex[:8]}"
    admin = main.set(database="postgres").render_as_string(hide_password=False)
    url = main.set(database=name).render_as_string(hide_password=False)
    engine = create_async_engine(admin, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        _alembic("upgrade", _LAST_RELEASED, url=url)
        assert await _old_tables_in_public(url) == []
        assert not await _schema_exists("conv", url)
        before = await _shape(url)
        for step in _STEPS:
            _alembic("upgrade", step, url=url)
            assert await _old_tables_in_public(url) == [], step
            after = await _shape(url)
            changed = {schema for schema in ("public", "conv") if before[schema] != after[schema]}
            assert len(changed) <= 1, (step, changed)
            before = after
        assert await _conv_tables(url) == _CONV_TABLES
        _alembic("downgrade", _LAST_RELEASED, url=url)
        assert not await _schema_exists("conv", url)
        assert await _old_tables_in_public(url) == []
    finally:
        async with engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await engine.dispose()


async def test_from_the_last_release_up_down_and_up_and_a_transcript_reads_through_the_api(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _cleanup()
    await _cleanup_issue_rows()
    try:
        _alembic("downgrade", _LAST_RELEASED)
        assert not await _schema_exists("conv")
        assert not await _execute("SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'meetings'")
        for step in _STEPS:
            _alembic("upgrade", step)
            assert await _old_tables_in_public() == [], step
        assert await _conv_tables() == _CONV_TABLES
        conversation_id, seeded = await _seed_at_0112()

        _alembic("upgrade", "head")
        assert await _link_parts(conversation_id) == _SEEDED_LINKS
        assert await _people_edges() == ["author"]
        await _execute(
            'UPDATE conv.passage_redactions SET start = NULL, "end" = NULL, text = NULL, purged_at = now(),'
            " purged_by_id = (SELECT id FROM users WHERE login = 'mcv_author') WHERE conversation_id = :c",
            c=conversation_id,
        )

        _alembic("downgrade", "0112")
        rows = await _execute(
            "SELECT passage_number, end_passage_number, link_type FROM passage_links WHERE conversation_id = :c"
            " ORDER BY passage_number",
            c=conversation_id,
        )
        assert [tuple(r) for r in rows] == _SEEDED_LINKS
        rows = await _execute(
            "SELECT CAST(passage_id AS text), CAST(end_passage_id AS text), target_issue_id FROM passage_links"
            " WHERE conversation_id = :c ORDER BY passage_number",
            c=conversation_id,
        )
        assert [tuple(r) for r in rows] == seeded
        assert await _people_edges() == ["author", "meeting_speaker"]
        rows = await _execute(
            'SELECT start, "end", text FROM conv.passage_redactions WHERE conversation_id = :c', c=conversation_id
        )
        assert [tuple(r) for r in rows] == [(None, None, None)]

        _alembic("downgrade", _LAST_RELEASED)
        assert not await _schema_exists("conv")
        _alembic("upgrade", "head")
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
        await _cleanup_issue_rows()

    world = await build_world(db_session, "MCH")
    meeting = await full_transcript(client, world, db_session)
    base = f"{world.base}{meeting.number}"
    passages = (await call(client, world, "participant", "GET", f"{base}/passages/")).json()["items"]
    # Split 1 at 8 made 4, the merge of 1 with it joined them again: 1, 2, 3 in order, 4 retired.
    assert [p["number"] for p in passages] == [1, 2, 3]
    assert passages[0]["text"] == "We ship on Friday, see CVC-1." and passages[0]["speaker"] == "Alex Kim"
    assert passages[2]["text"] == "[redacted]" and SECRET not in str(passages)
    history = (await call(client, world, "participant", "GET", f"{base}/revisions/")).json()["items"]
    assert [r["action"] for r in history] == ["import", "split", "merge", "redact"]
    redactions = (await call(client, world, "participant", "GET", f"{base}/redactions/")).json()
    assert redactions["total_count"] == 1 and not redactions["items"][0].get("text")
    links = (await call(client, world, "participant", "GET", f"{base}/passage-links/")).json()["items"]
    assert [([(p["from"], p["to"]) for p in link["parts"]], link["link_type"]) for link in links] == [
        ([(2, None)], "discussed")
    ]
    speakers = (await call(client, world, "participant", "GET", f"{base}/speakers/")).json()["items"]
    assert {s["label"]: s["mapped_by"] for s in speakers}["Alex Kim"] == "person"


# ---------------------------------------------------------------------------
# Revision by revision, with data of the kind each one touches
# ---------------------------------------------------------------------------


async def _seed() -> tuple[int, int]:
    """A project, a meeting conversation and its meeting; ``(conversation id, project id)``."""
    rows = await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration conversations', 'mcv', :key, 'mcv', 1, false, false, 0) RETURNING id",
        key=_KEY,
    )
    project_id = int(rows[0][0])
    rows = await _execute(
        "INSERT INTO conv.conversations (project_id, kind, number, lock_version) VALUES (:p, 'meeting', 1, 1)"
        " RETURNING id",
        p=project_id,
    )
    conversation_id = int(rows[0][0])
    await _execute(
        "INSERT INTO meetings (project_id, number, title, starts_at, status, transcript_status, lock_version,"
        " conversation_id) VALUES (:p, 1, 'Vault sync', now(), 'held', 'imported', 1, :c)",
        p=project_id,
        c=conversation_id,
    )
    return conversation_id, project_id


async def _passage(conversation_id: int, project_id: int, number: int, text_: str, kind: str = "meeting") -> str:
    passage_id = str(uuid7_at(datetime(2026, 12, 3, 3, 0, tzinfo=UTC)))
    await _execute(
        "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at,"
        " text_origin, text, lock_version) VALUES (:k, :id, :c, :p, :n, :n, now(), 'transcription', :t, 1)",
        k=kind,
        id=passage_id,
        c=conversation_id,
        p=project_id,
        n=number,
        t=text_,
    )
    return passage_id


async def _cleanup() -> None:
    await _execute(
        "DELETE FROM security_audit_logs WHERE event_type = 'project_people_edges_changed'"
        " AND details ->> 'project_key' = :key",
        key=_KEY,
    )
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    if await _schema_exists("conv"):
        await _execute(
            "DELETE FROM conv.conversations c WHERE NOT EXISTS (SELECT 1 FROM projects p WHERE p.id = c.project_id)"
        )


async def test_0105_keeps_a_passage_to_its_conversations_kind_and_a_meeting_passage_in_order() -> None:
    await _cleanup()
    try:
        conversation_id, project_id = await _seed()
        await _passage(conversation_id, project_id, 1, "Good morning.")
        with pytest.raises(IntegrityError):  # a chat passage in a meeting's conversation
            await _passage(conversation_id, project_id, 2, "Hello.", kind="chat")
        with pytest.raises(IntegrityError):  # a meeting passage without a position
            await _execute(
                "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, occurred_at, text_origin,"
                " text, lock_version) VALUES ('meeting', :id, :c, :p, 3, now(), 'transcription', 'x', 1)",
                id=str(uuid7_at(datetime(2026, 12, 3, tzinfo=UTC))),
                c=conversation_id,
                p=project_id,
            )
        # Deleting the conversation deletes its passages (inside conv).
        await _execute("DELETE FROM conv.conversations WHERE id = :c", c=conversation_id)
        assert await _execute("SELECT 1 FROM conv.passages WHERE conversation_id = :c", c=conversation_id) == []
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


async def test_0111_down_drops_the_hidden_text_and_keeps_the_placeholder() -> None:
    await _cleanup()
    try:
        conversation_id, project_id = await _seed()
        await _passage(conversation_id, project_id, 1, "Code [redacted].")
        at = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
        edit_id, redact_id, redaction_id = (str(uuid7_at(at)) for _ in range(3))
        await _execute(
            "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action, old_text, new_text)"
            " VALUES ('meeting', :e, :c, 1, 'edit_text', '[redacted]', '[redacted]'),"
            " ('meeting', :r, :c, 1, 'redact', NULL, NULL)",
            e=edit_id,
            r=redact_id,
            c=conversation_id,
        )
        await _execute(
            'INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start, "end",'
            " text) VALUES ('meeting', :id, :c, 1, :r, 5, 9, '4417')",
            id=redaction_id,
            c=conversation_id,
            r=redact_id,
        )
        await _execute(
            "INSERT INTO conv.passage_revision_originals (kind, revision_id, conversation_id, redaction_id, old_text,"
            " new_text) VALUES ('meeting', :e, :c, :red, 'Code 4471.', 'Code 4417.')",
            e=edit_id,
            c=conversation_id,
            red=redaction_id,
        )
        _alembic("downgrade", "0110")
        assert {"passage_redactions", "passage_revision_originals"}.isdisjoint(await _conv_tables())
        history = await _execute(
            "SELECT action, old_text FROM conv.passage_revisions WHERE conversation_id = :c ORDER BY seq",
            c=conversation_id,
        )
        assert [tuple(r) for r in history] == [("edit_text", "[redacted]")]
        texts = await _execute("SELECT text FROM conv.passages WHERE conversation_id = :c", c=conversation_id)
        assert texts[0][0] == "Code [redacted]."
        _alembic("upgrade", "0111")
        assert {"passage_redactions", "passage_revision_originals"} <= await _conv_tables()
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


async def _issue(project_id: int) -> int:
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"INSERT INTO {table} (name) VALUES ('MCV lookup')")
    await _execute("INSERT INTO users (login, email, display_name) VALUES ('mcv_author', 'mcv@example.test', 'A')")
    lookup = "(SELECT id FROM {table} WHERE name = 'MCV lookup')"
    rows = await _execute(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
        " author_id, subject, lock_version)"
        f" SELECT p.id, p.key, 1, {lookup.format(table='trackers')}, {lookup.format(table='issue_statuses')},"
        f" {lookup.format(table='issue_priorities')}, (SELECT id FROM users WHERE login = 'mcv_author'),"
        " 'Roadmap', 1 FROM projects p WHERE p.id = :p RETURNING id",
        p=project_id,
    )
    return int(rows[0][0])


async def _cleanup_issue_rows() -> None:
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = 'MCV lookup'")
    await _execute("DELETE FROM users WHERE login = 'mcv_author'")


#: The links seeded at 0112: ``(passage number, range end number, type)``.
_SEEDED_LINKS = [(1, None, "discussed"), (2, 3, "action_for")]


async def _seed_at_0112() -> tuple[int, list[tuple[str, str | None, int]]]:
    """At 0112: a meeting of three passages, a redaction of the third, links as 0112 stores them.

    Returns the conversation and, per link, its ``(passage id, range end id, target issue id)``.

    The project shows meeting speakers in its link graph, which 0134 switches off.
    """
    conversation_id, project_id = await _seed()
    await _execute(
        "UPDATE projects SET settings = CAST(:s AS jsonb) WHERE id = :p",
        s='{"graph_people_edges": ["author", "meeting_speaker"]}',
        p=project_id,
    )
    first = await _passage(conversation_id, project_id, 1, "Close MCV-1 first.")
    second = await _passage(conversation_id, project_id, 2, "The vendor sends the keys.")
    third = await _passage(conversation_id, project_id, 3, "Code [redacted].")
    redact_id, redaction_id = (str(uuid7_at(datetime(2026, 12, 3, 3, 0, tzinfo=UTC))) for _ in range(2))
    await _execute(
        "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action)"
        " VALUES ('meeting', :r, :c, 3, 'redact')",
        r=redact_id,
        c=conversation_id,
    )
    await _execute(
        'INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start, "end",'
        " text) VALUES ('meeting', :id, :c, 3, :r, 5, 9, '4417')",
        id=redaction_id,
        c=conversation_id,
        r=redact_id,
    )
    issue_id = await _issue(project_id)
    seeded: list[tuple[str, str | None, int]] = []
    for (number, end_number, link_type), passage, end in zip(
        _SEEDED_LINKS, (first, second), (None, third), strict=True
    ):
        await _execute(
            "INSERT INTO passage_links (conversation_id, passage_id, passage_number, end_passage_id,"
            " end_passage_number, link_type, target_issue_id, origin) VALUES (:c, :p, :n, :e, :en, :t, :i, 'person')",
            c=conversation_id,
            p=passage,
            n=number,
            e=end,
            en=end_number,
            t=link_type,
            i=issue_id,
        )
        seeded.append((passage, end, issue_id))
    return conversation_id, seeded


async def _link_parts(conversation_id: int) -> list[tuple]:
    """At head: each link of the conversation as its excerpt's parts, ``(first, last, type)`` per part."""
    rows = await _execute(
        "SELECT x.passage_number, x.end_passage_number, l.link_type FROM passage_links l"
        " JOIN conv.excerpt_parts x ON x.excerpt_id = l.excerpt_id"
        " WHERE l.conversation_id = :c ORDER BY x.passage_number, x.position",
        c=conversation_id,
    )
    return [tuple(r) for r in rows]


async def _people_edges() -> list[str]:
    rows = await _execute("SELECT settings -> 'graph_people_edges' FROM projects WHERE key = :key", key=_KEY)
    return list(rows[0][0])


async def test_0112_down_drops_the_links_and_keeps_the_passages() -> None:
    """Seeded at 0112, where a link names its passages itself (0133 moves them into an excerpt)."""
    await _cleanup()
    await _cleanup_issue_rows()
    try:
        _alembic("downgrade", "0112")
        conversation_id, project_id = await _seed()
        first = await _passage(conversation_id, project_id, 1, "Close MCV-1 first.")
        second = await _passage(conversation_id, project_id, 2, "And then MCV-1 again.")
        issue_id = await _issue(project_id)
        insert = (
            "INSERT INTO passage_links (conversation_id, passage_id, passage_number, end_passage_id,"
            " end_passage_number, link_type, target_issue_id, origin) VALUES (:c, :p, 1, :e, :en, :t, :i, 'person')"
        )
        values = {"c": conversation_id, "p": first, "i": issue_id}
        await _execute(insert, **values, e=second, en=2, t="discussed")
        for bad in (
            {"e": second, "en": None, "t": "action_for"},  # a range end comes with its number
            {"e": None, "en": 2, "t": "action_for"},  # and a number with its end
            {"e": first, "en": 1, "t": "action_for"},  # a range ends on another passage
            {"e": None, "en": None, "t": "discussed"},  # one link per passage, type and target
        ):
            with pytest.raises(IntegrityError):
                await _execute(insert, **values, **bad)
        _alembic("downgrade", "0111")
        assert not await _execute("SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'passage_links'")
        rows = await _execute("SELECT count(*) FROM conv.passages WHERE conversation_id = :c", c=conversation_id)
        assert rows[0][0] == 2
        _alembic("upgrade", "0112")
        await _execute(insert, **values, e=None, en=None, t="discussed")
        rows = await _execute("SELECT count(*) FROM passage_links WHERE conversation_id = :c", c=conversation_id)
        assert rows[0][0] == 1
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
        await _cleanup_issue_rows()


async def test_0105_gives_a_meeting_that_exists_its_conversation_back() -> None:
    """A database taken down to 0104 and up again: meetings keep the conversation they name, with members."""
    await _cleanup()
    try:
        conversation_id, project_id = await _seed()
        await _execute("INSERT INTO users (login, email, display_name) VALUES ('mcv_owner', 'own@example.test', 'O')")
        await _execute(
            "UPDATE meetings SET author_id = (SELECT id FROM users WHERE login = 'mcv_owner'),"
            " visibility = 'participants' WHERE conversation_id = :c",
            c=conversation_id,
        )
        _alembic("downgrade", "0104")
        assert not await _schema_exists("conv")
        _alembic("upgrade", "0105")
        rows = await _execute(
            "SELECT project_id, kind, number, access FROM conv.conversations WHERE id = :c", c=conversation_id
        )
        assert [tuple(r) for r in rows] == [(project_id, "meeting", 1, "members")]
        members = await _execute(
            "SELECT role FROM conv.conversation_members WHERE conversation_id = :c", c=conversation_id
        )
        assert [r[0] for r in members] == ["owner"]
        # The identity continues after the ids taken over.
        _alembic("upgrade", "head")
        rows = await _execute(
            "INSERT INTO conv.conversations (project_id, kind, number, lock_version) VALUES (:p, 'chat', 1, 1)"
            " RETURNING id",
            p=project_id,
        )
        assert rows[0][0] > conversation_id
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
        await _execute("DELETE FROM users WHERE login = 'mcv_owner'")
