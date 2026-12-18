"""The conversations boundary in the database: no foreign key and no unlisted SQL join crosses schema ``conv``.

- **Foreign keys** (``pg_constraint``): none links a ``conv`` table and a
  core table, in either direction. A scratch key made inside the test is
  found, so the query is not blind.
- **Statements.** With the SQL recorder on, a scripted run drives every
  conversations service through REST and the facade (import, passages,
  speakers and their mapping, edit, split, merge, redaction and its list,
  verify, history, passage links and their list, quotes, an issue from a
  passage, the issue-key rule, the external participant directory, transcript
  lengths for media checks, the orphan sweep, a meeting's and a project's
  delete). Every statement that names a ``conv`` table and a core table
  together must be on the allow-list
  (``specivo/conversations/cross_schema_allowlist.py``), checked by
  ``specivo.testing.cross_schema.violation``. The text of the SQL is checked,
  so raw SQL counts like ORM statements. A new join of ``conv.passages`` and
  ``issues`` is caught.
- **Deletes through the facade**: a project's delete removes its
  conversations in the same transaction.

Detection by recorded statements (not a static scan of the code): SQL is
built in many places from composable parts (a visibility clause from one
module, a join from another), so only the statement as sent shows what it
joins.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.models.base import Base
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.services import acting_principal
from specivo.services.conversation_orphans import sweep_and_audit
from specivo.services.meeting_media_checks import transcript_ends
from specivo.services.passage_link_rules import link_conversation
from specivo.services.project_service import ProjectService
from specivo.testing.cross_schema import tables_in, tags_in, violation
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import import_transcript, issue_quotes_path, link, session_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CORE_TABLES = frozenset(t.name for t in Base.metadata.tables.values() if t.schema is None)

CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "The rollout plan needs one more review before Friday."),
    ("Alex Kim", "Then we ship on Monday."),
    ("Nok Sriwan", "Agreed."),
    ("Somchai Jaidee", "I will update the release notes today."),
)

_CROSSING_KEYS = text(
    """
    SELECT c.conname, sn.nspname, s.relname, tn.nspname, t.relname
    FROM pg_constraint c
    JOIN pg_class s ON s.oid = c.conrelid
    JOIN pg_namespace sn ON sn.oid = s.relnamespace
    JOIN pg_class t ON t.oid = c.confrelid
    JOIN pg_namespace tn ON tn.oid = t.relnamespace
    WHERE c.contype = 'f' AND sn.nspname <> tn.nspname AND 'conv' IN (sn.nspname, tn.nspname)
    ORDER BY c.conname
    """
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "CVB")


# ---------------------------------------------------------------------------
# Foreign keys
# ---------------------------------------------------------------------------


async def test_no_foreign_key_crosses_the_schema(db_session: AsyncSession) -> None:
    assert (await db_session.execute(_CROSSING_KEYS)).all() == []


async def test_a_crossing_foreign_key_is_found(db_session: AsyncSession) -> None:
    # Scratch tables of its own, so no lock is taken on a table other tests use; rolled back after.
    async with db_session.begin_nested() as scratch:
        await db_session.execute(text("SET LOCAL lock_timeout = '5s'"))
        await db_session.execute(text("CREATE TABLE public.boundary_probe_target (id integer PRIMARY KEY)"))
        await db_session.execute(
            text(
                "CREATE TABLE conv.boundary_probe (user_id integer "
                "CONSTRAINT fk_boundary_probe_user REFERENCES public.boundary_probe_target (id))"
            )
        )
        found = (await db_session.execute(_CROSSING_KEYS)).all()
        await scratch.rollback()
    assert [tuple(row) for row in found] == [
        ("fk_boundary_probe_user", "conv", "boundary_probe", "public", "boundary_probe_target")
    ]
    assert (await db_session.execute(_CROSSING_KEYS)).all() == []


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------


class _Statements:
    """Every statement the engine ran inside :meth:`recording`, kept across blocks."""

    def __init__(self) -> None:
        self.all: list[str] = []

    @contextmanager
    def recording(self, db: AsyncSession) -> Iterator[None]:
        with recorded_statements(db) as statements:
            yield
        self.all.extend(statements)

    def touching_conv(self) -> list[str]:
        return [s for s in self.all if tables_in(s, CORE_TABLES)[0]]

    def violations(self) -> list[tuple[str, str]]:
        found = []
        for statement in self.all:
            why = violation(statement, CORE_TABLES)
            if why is not None:
                found.append((why, statement))
        return found


async def _ok(resp: object, status: int = 200) -> dict:
    assert resp.status_code == status, resp.text  # type: ignore[attr-defined]
    return resp.json() if resp.content else {}  # type: ignore[attr-defined]


async def _passage(client: AsyncClient, w: World, number: int, passage: int) -> dict:
    resp = await call(client, w, "author", "GET", f"{w.base}{number}/passages/")
    items = (await _ok(resp))["items"]
    return next(p for p in items if p["number"] == passage)


async def _scripted_run(client: AsyncClient, w: World, db: AsyncSession, recorder: _Statements) -> int:
    """Drive every conversations service once; the meeting's number."""
    await add_issue(db, w, "Rollout")
    key = f"{w.project.key}-{w.issues['Rollout'].sequence_number}"
    with recorder.recording(db):
        number = int((await create_meeting(client, w, participants=[{"user_id": w.user("participant").id}]))["number"])
        await _ok(await import_transcript(client, w, number, *CUES), 201)
        base = f"{w.base}{number}"
        await _ok(await call(client, w, "author", "GET", f"{base}/passages/", params={"q": "rollout"}))
        speakers = (await _ok(await call(client, w, "author", "GET", f"{base}/speakers/")))["items"]
        nok = next(s for s in speakers if s["label"] == "Nok Sriwan")
        somchai = next(s for s in speakers if s["label"] == "Somchai Jaidee")
        await _ok(
            await call(
                client, w, "author", "PATCH", f"{base}/speakers/{nok['id']}/", json={"user_id": w.user("member").id}
            )
        )
        await _ok(
            await call(
                client, w, "author", "PATCH", f"{base}/speakers/{somchai['id']}/", json={"external_name": "S. Jaidee"}
            )
        )
        # Links, their list, the quotes, an issue from a passage.
        await _ok(await link(client, w, "author", number, 2, key), 201)
        await _ok(await link(client, w, "author", number, 3, key, end_number=4), 201)
        await _ok(await call(client, w, "author", "GET", f"{base}/passage-links/"))
        await _ok(await call(client, w, "member", "GET", issue_quotes_path(key)))
        body = {
            "subject": "Update the release notes",
            "tracker_id": w.tracker_id,
            "copy_quote": True,
            "parts": [{"from": 5}, {"from": 2, "to": 3}],
        }
        await _ok(await call(client, w, "manager", "POST", f"{base}/excerpt-issue/", json=body), 201)
        # Excerpts: list, make, change, read.
        made = await call(client, w, "author", "POST", f"{base}/excerpts/", json={"parts": [{"from": 1}]})
        await _ok(made, 201)
        excerpt = f"{base}/excerpts/{made.json()['id']}/"
        await _ok(await call(client, w, "author", "PATCH", excerpt, json={"title": "Opening", "parts": [{"from": 4}]}))
        await _ok(await call(client, w, "author", "GET", f"{base}/excerpts/"))
        await _ok(await call(client, w, "author", "GET", excerpt))
        # Review: edit, split, merge, redact; the links follow.
        first = await _passage(client, w, number, 1)
        edit = {"text": "Good morning, everyone. ACME-1 first.", "lock_version": first["lock_version"]}
        await _ok(await call(client, w, "author", "PATCH", f"{base}/passages/1/", json=edit))
        await _ok(await call(client, w, "author", "POST", f"{base}/passages/2/split/", json={"at": 18}))
        await _ok(await call(client, w, "author", "POST", f"{base}/passages/3/merge/", json={"force": True}))
        # The issue-key rule, as its task runs it.
        conversation_id = await db.scalar(
            select(Meeting.conversation_id).where(Meeting.project_id == w.project.id, Meeting.number == number)
        )
        with acting_principal.autonomous():
            await link_conversation(db, int(conversation_id or 0))
        # A redaction, verify, the history, the redactions (a signed-in person).
        headers = await session_headers(client, w, "manager")
        redact = {"start": 0, "end": 4, "lock_version": (await _passage(client, w, number, 1))["lock_version"]}
        await _ok(await client.post(f"{base}/passages/1/redact/", json=redact, headers=headers))
        await _ok(await client.post(f"{base}/verify/", headers=headers))
        await _ok(await client.get(f"{base}/revisions/", headers=headers))
        await _ok(await client.get(f"{base}/redactions/", headers=headers))
        # The external participant directory (its visibility reads the transcripts' speakers).
        await _ok(await call(client, w, "author", "GET", f"/api/v1/projects/{w.project.key}/external-participants/"))
        # Transcript lengths for the media checks.
        meeting_id = await db.scalar(
            select(Meeting.id).where(Meeting.project_id == w.project.id, Meeting.number == number)
        )
        assert (await transcript_ends(db, [int(meeting_id or 0)]))[int(meeting_id or 0)] > 0
        # The orphan sweep.
        await sweep_and_audit(db)
    return number


async def test_a_run_over_every_conversations_service_joins_the_schemas_only_as_listed(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    recorder = _Statements()
    number = await _scripted_run(client, world, db_session, recorder)
    with recorder.recording(db_session):
        await _ok(await call(client, world, "manager", "DELETE", f"{world.base}{number}/"), 204)

    assert recorder.violations() == []
    # The run reached the conversations side for real, and every allowed join was exercised.
    conv_sql = recorder.touching_conv()
    for table in ("conversations", "conversation_members", "passages", "speakers", "passage_revisions"):
        assert any(f"conv.{table}" in s for s in conv_sql), table
    assert set().union(*(tags_in(s) for s in recorder.all)) == {
        "passage_link_order",
        "external_participant_use",
    }


@pytest.mark.allow_cross_schema_sql  # the statements cross on purpose: the harness guard would fail it
async def test_a_new_join_of_passages_and_issues_is_caught(db_session: AsyncSession) -> None:
    with recorded_statements(db_session) as statements:
        await db_session.execute(select(Passage.id).join(Issue, Issue.id == Passage.number).limit(1))
        await db_session.execute(text("SELECT p.id FROM conv.passages p JOIN public.issues i ON i.id = p.number"))
    found = [violation(s, CORE_TABLES) for s in statements]
    assert all(why is not None and "no allow-list entry" in why for why in found), found


# ---------------------------------------------------------------------------
# A project's delete
# ---------------------------------------------------------------------------


# Deleting the project drops its vector partitions, which waits for the tables a
# vector_storage test on another worker holds: queue with those tests instead.
@pytest.mark.vector_storage
async def test_deleting_a_project_removes_its_conversations_in_the_same_transaction(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = int((await create_meeting(client, world))["number"])
    await _ok(await import_transcript(client, world, number, *CUES), 201)
    project_id = world.project.id

    async def counts() -> tuple[int, int]:
        conversations = await db_session.scalar(
            select(func.count()).select_from(Conversation).where(Conversation.project_id == project_id)
        )
        passages = await db_session.scalar(
            select(func.count()).select_from(Passage).where(Passage.project_id == project_id)
        )
        return int(conversations or 0), int(passages or 0)

    assert await counts() == (1, len(CUES))
    with recorded_statements(db_session) as statements:
        await ProjectService().delete(db_session, world.project)
        # Not committed yet: the conversations went in the project's own transaction.
        assert await counts() == (0, 0)
    assert any(s.lstrip().upper().startswith("DELETE FROM CONV.CONVERSATIONS") for s in statements)
    assert all(violation(s, CORE_TABLES) is None for s in statements)
