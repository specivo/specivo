"""Migration 0103 adds link provenance and labels existing rows without guessing a person.

Seeded at 0102 with one row of every kind: a text link; a typed link with an
accepted suggestion and one without; relations with a history entry by a user
(no key, as relation history always was), with a person's key and with a
service account's key, matched through an issue's old key, on an imported
issue, from an accepted suggestion, and with no history; and a concept
mention. After the upgrade each carries its expected origin and attribution,
``unknown`` wherever the data does not prove more. Re-running the backfill
changes nothing, and labelling from scratch in tiny batches gives the same
result. The downgrade drops the columns and keeps the rows; upgrading again
gives the same labels.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way. Rows it inserts are committed for real
and deleted at the end.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0103_link_provenance.py"
_KEY = "MPVA"
_NAME = "Migration 0103"
_PERSON = "mpv_person"
_BOT = "mpv_bot"
_DECIDED = datetime(2026, 5, 6, 7, 8, tzinfo=UTC)
_TABLES = ("entity_links", "issue_relations", "concept_mentions")
_COLUMNS = (
    "origin",
    "origin_detail",
    "created_by_id",
    "created_via_api_key_id",
    "created_agent_session_id",
    "created_on_behalf_of_id",
    "created_autonomous",
    "confirmed_by_id",
    "confirmed_via_api_key_id",
    "confirmed_on_behalf_of_id",
    "confirmed_at",
    "confirmed_channel_unknown",
)


_FLAGS = ("created_autonomous", "confirmed_channel_unknown")


def _revisions() -> tuple[str, str]:
    source = _MIGRATION.read_text(encoding="utf-8")
    revision = re.search(r'^revision = "([^"]+)"', source, re.M)
    down = re.search(r'^down_revision = "([^"]+)"', source, re.M)
    assert revision and down
    return revision.group(1), down.group(1)


def _migration_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0103", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


async def _one(sql: str, **params):
    [row] = await _execute(sql, **params)
    return row[0]


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM embedding_models WHERE name = :name", name=_NAME)
    await _execute(
        "DELETE FROM api_keys WHERE user_id IN (SELECT id FROM users WHERE login IN (:a, :b))", a=_PERSON, b=_BOT
    )
    await _execute("DELETE FROM users WHERE login IN (:a, :b)", a=_PERSON, b=_BOT)
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)


class Seed:
    """Ids of the seeded rows, by name."""

    def __init__(self) -> None:
        self.ids: dict[str, int] = {}

    async def insert(self, label: str, sql: str, /, **params) -> int:
        self.ids[label] = await _one(sql + " RETURNING id", **params)
        return self.ids[label]

    def __getitem__(self, name: str) -> int:
        return self.ids[name]


async def _seed() -> Seed:
    s = Seed()
    project = await s.insert(
        "project",
        "INSERT INTO projects (name, key, identifier, path, status, is_public, settings, issue_sequence) "
        "VALUES (:key, :key, 'mpva', 'mpva', 1, false, '{}', 0)",
        key=_KEY,
    )
    person = await s.insert(
        "person", "INSERT INTO users (login, email, display_name) VALUES (:l, 'mpv-p@example.com', 'P')", l=_PERSON
    )
    bot = await s.insert(
        "bot",
        "INSERT INTO users (login, email, display_name, is_service_account) "
        "VALUES (:l, 'mpv-b@example.com', 'B', true)",
        l=_BOT,
    )
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await s.insert(table, f"INSERT INTO {table} (name) VALUES (:name)", name=_NAME)
    for n in range(1, 11):
        await s.insert(
            f"i{n}",
            "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id, "
            "author_id, subject, lock_version) VALUES (:p, :key, :n, :t, :s, :pr, :u, :subject, 0)",
            p=project,
            key=_KEY,
            n=n,
            t=s["trackers"],
            s=s["issue_statuses"],
            pr=s["issue_priorities"],
            u=person,
            subject=f"Issue {n}",
        )
    wiki = await s.insert("wiki", "INSERT INTO wikis (project_id) VALUES (:p)", p=project)
    guide = await s.insert(
        "guide", "INSERT INTO wiki_pages (wiki_id, title, slug) VALUES (:w, 'Guide', 'guide')", w=wiki
    )
    person_key = await s.insert(
        "person_key",
        "INSERT INTO api_keys (user_id, name, key_prefix, key_hash) VALUES (:u, 'p', 'spv_mpvp', 'mpv-hash-person')",
        u=person,
    )
    bot_key = await s.insert(
        "bot_key",
        "INSERT INTO api_keys (user_id, name, key_prefix, key_hash) VALUES (:u, 'b', 'spv_mpvb', 'mpv-hash-bot')",
        u=bot,
    )
    model = await s.insert(
        "model",
        "INSERT INTO embedding_models (name, provider, model_name, dimensions) VALUES (:n, 'mock', 'mpv-e5', 4)",
        n=_NAME,
    )

    # Links.
    await s.insert(
        "text_link",
        "INSERT INTO entity_links (source_type, source_issue_id, source_project_id, kind, target_type, "
        "target_issue_id, target_project_id, target_ref) VALUES ('issue', :a, :p, 'mention', 'issue', :b, :p, :ref)",
        a=s["i1"],
        b=s["i2"],
        p=project,
        ref=f"{_KEY}-2",
    )
    await s.insert(
        "typed_accepted",
        "INSERT INTO entity_links (source_type, source_wiki_page_id, source_project_id, kind, target_type, "
        "target_issue_id, target_project_id, target_ref, link_type) "
        "VALUES ('wiki_page', :g, :p, 'typed_link', 'issue', :i, :p, :ref, 'documents')",
        g=guide,
        i=s["i3"],
        p=project,
        ref=f"{_KEY}-3",
    )
    # The suggestion is stored in pair order (issue first), the link points the other way.
    await _execute(
        "INSERT INTO entity_suggestions (project_id, model_id, source_issue_id, target_wiki_page_id, score, status, "
        "decided_by_id, decided_at) VALUES (:p, :m, :i, :g, 0.9, 'accepted', :u, :at)",
        p=project,
        m=model,
        i=s["i3"],
        g=guide,
        u=person,
        at=_DECIDED,
    )
    await s.insert(
        "typed_bare",
        "INSERT INTO entity_links (source_type, source_wiki_page_id, source_project_id, kind, target_type, "
        "target_issue_id, target_project_id, target_ref, link_type) "
        "VALUES ('wiki_page', :g, :p, 'typed_link', 'issue', :i, :p, :ref, 'see_also')",
        g=guide,
        i=s["i4"],
        p=project,
        ref=f"{_KEY}-4",
    )

    # Relations, and the history entries the relation service wrote for them.
    async def relation(name: str, a: str, b: str, kind: str) -> None:
        await s.insert(
            name,
            "INSERT INTO issue_relations (issue_from_id, issue_to_id, relation_type) VALUES (:a, :b, :k)",
            a=s[a],
            b=s[b],
            k=kind,
        )

    sequence = iter(range(1, 100))

    async def history(issue: str, user: int, label: str, other_key: str, api_key: int | None = None) -> None:
        journal = await _one(
            "INSERT INTO journals (issue_id, project_id, user_id, sequence, api_key_id) "
            "VALUES (:i, :p, :u, :seq, :k) RETURNING id",
            i=s[issue],
            p=project,
            u=user,
            seq=next(sequence),
            k=api_key,
        )
        await _execute(
            "INSERT INTO journal_details (journal_id, property, prop_key, new_value) VALUES (:j, 'relation', :l, :v)",
            j=journal,
            l=label,
            v=other_key,
        )

    await relation("by_user", "i1", "i2", "blocks")  # a browser click or an MCP call: history cannot tell
    await history("i1", person, "blocks", f"{_KEY}-2")
    await history("i2", person, "blocked", f"{_KEY}-1")
    await relation("by_person_key", "i3", "i4", "relates")
    await history("i3", person, "relates", f"{_KEY}-4", api_key=person_key)
    await relation("by_bot_key", "i5", "i6", "precedes")
    await history("i6", bot, "follows", f"{_KEY}-5", api_key=bot_key)
    await relation("via_old_key", "i2", "i5", "relates")
    await _execute(
        "INSERT INTO issue_ref_aliases (old_project_key, old_sequence_number, issue_id) VALUES ('OLDK', 77, :i)",
        i=s["i5"],
    )
    await history("i2", person, "relates", "OLDK-77")
    await relation("imported", "i7", "i8", "relates")
    await _execute(
        "INSERT INTO issue_source_refs (issue_id, source_system, ref, label) VALUES (:i, 'tracker-x', '7', 'X-7')",
        i=s["i7"],
    )
    await relation("accepted", "i6", "i9", "relates")
    await history("i6", person, "relates", f"{_KEY}-9")
    await _execute(
        "INSERT INTO entity_suggestions (project_id, model_id, source_issue_id, target_issue_id, score, status, "
        "decided_by_id, decided_at) VALUES (:p, :m, :a, :b, 0.9, 'accepted', :u, :at)",
        p=project,
        m=model,
        a=s["i6"],
        b=s["i9"],
        u=person,
        at=_DECIDED,
    )
    await relation("no_history", "i9", "i10", "duplicates")

    concept = await _one(
        "INSERT INTO entity_concepts (project_id, name, normalized, kind) "
        "VALUES (:p, 'Billing', 'billing', 'feature') RETURNING id",
        p=project,
    )
    await s.insert(
        "mention",
        "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end, confidence) "
        "VALUES (:c, :i, 'Billing', 0, 7, 0.8)",
        c=concept,
        i=s["i1"],
    )
    return s


async def _provenance(table: str, row_id: int) -> dict:
    [row] = await _execute(f"SELECT {', '.join(_COLUMNS)} FROM {table} WHERE id = :id", id=row_id)
    return dict(zip(_COLUMNS, row, strict=True))


async def _snapshot(s: Seed) -> dict:
    names = {
        "entity_links": ("text_link", "typed_accepted", "typed_bare"),
        "issue_relations": (
            "by_user",
            "by_person_key",
            "by_bot_key",
            "via_old_key",
            "imported",
            "accepted",
            "no_history",
        ),
        "concept_mentions": ("mention",),
    }
    return {name: await _provenance(table, s[name]) for table, group in names.items() for name in group}


def _expected(s: Seed) -> dict[str, dict]:
    blank = dict.fromkeys(_COLUMNS) | {"created_autonomous": False, "confirmed_channel_unknown": False}
    # Who accepted is known; whether in a browser or through MCP is not.
    confirmed = {"confirmed_by_id": s["person"], "confirmed_at": _DECIDED, "confirmed_channel_unknown": True}
    return {
        "text_link": blank | {"origin": "text"},
        "typed_accepted": blank | {"origin": "similarity", "origin_detail": "mpv-e5"} | confirmed,
        "typed_bare": blank | {"origin": "unknown"},
        "by_user": blank | {"origin": "unknown", "created_by_id": s["person"]},
        "by_person_key": blank
        | {
            "origin": "agent",
            "created_by_id": s["person"],
            "created_via_api_key_id": s["person_key"],
            "created_on_behalf_of_id": s["person"],
        },
        "by_bot_key": blank | {"origin": "agent", "created_by_id": s["bot"], "created_via_api_key_id": s["bot_key"]},
        "via_old_key": blank | {"origin": "unknown", "created_by_id": s["person"]},
        "imported": blank | {"origin": "import", "origin_detail": "tracker-x"},
        "accepted": blank | {"origin": "similarity", "origin_detail": "mpv-e5"} | confirmed,
        "no_history": blank | {"origin": "unknown"},
        "mention": blank | {"origin": "llm"},
    }


async def _columns(table: str) -> set[str]:
    rows = await _execute("SELECT column_name FROM information_schema.columns WHERE table_name = :t", t=table)
    return {r[0] for r in rows}


async def _rerun_backfill(batch: int, *, from_scratch: bool, s: Seed) -> None:
    """Run the migration's backfill again; *from_scratch* first clears the labels of the seeded rows."""
    module = _migration_module()
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            if from_scratch:
                for table in _TABLES:
                    await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN origin DROP NOT NULL"))
                    await conn.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_origin"))
                resets = (
                    ", ".join(f"{c} = NULL" for c in _COLUMNS if c not in _FLAGS)
                    + ", "
                    + ", ".join(f"{c} = false" for c in _FLAGS)
                )
                await conn.execute(
                    text(f"UPDATE entity_links SET {resets} WHERE source_project_id = :p"), {"p": s["project"]}
                )
                await conn.execute(
                    text(
                        f"UPDATE issue_relations SET {resets}"
                        " WHERE issue_from_id IN (SELECT id FROM issues WHERE project_id = :p)"
                    ),
                    {"p": s["project"]},
                )
                await conn.execute(text(f"UPDATE concept_mentions SET {resets} WHERE id = :id"), {"id": s["mention"]})
            await conn.run_sync(lambda sync: module.backfill(sync, batch=batch))
            if from_scratch:
                for table in _TABLES:
                    await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN origin SET NOT NULL"))
                    await conn.execute(
                        text(f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_origin CHECK ({module._origin_check()})")
                    )
    finally:
        await engine.dispose()


async def test_backfill_labels_every_kind_and_the_downgrade_round_trips() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert "origin" not in await _columns("issue_relations")
        s = await _seed()

        _alembic("upgrade", revision)
        labelled = await _snapshot(s)
        assert labelled == _expected(s)
        assert await _one("SELECT count(*) FROM issue_relations WHERE origin IS NULL") == 0

        # Re-running changes nothing; labelling from scratch in tiny batches gives the same labels.
        await _rerun_backfill(5000, from_scratch=False, s=s)
        assert await _snapshot(s) == labelled
        await _rerun_backfill(2, from_scratch=True, s=s)
        assert await _snapshot(s) == labelled

        _alembic("downgrade", down)
        for table in _TABLES:
            assert not {"origin", "created_by_id", "confirmed_at"} & await _columns(table)
        assert "rejected_at" not in await _columns("concept_mentions")
        assert "on_behalf_of_id" not in await _columns("journals")
        assert "decided_via_api_key_id" not in await _columns("entity_suggestions")
        assert await _one("SELECT count(*) FROM issue_relations WHERE id = :id", id=s["by_user"]) == 1
        assert await _one("SELECT count(*) FROM entity_links WHERE id = :id", id=s["typed_accepted"]) == 1

        _alembic("upgrade", revision)
        assert await _snapshot(s) == labelled
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
