"""Migration 0133 turns every passage link, decision source and action item source into an excerpt and back.

Seeded at 0132: a meeting with a real conversation and five passages, and rows of every shape that
cites them: a link to one whole passage, to a span of one, to a range, to a range with offsets (and
an offset given up), a rule link, a rejected rule link, a link to a page, a link of a conversation
that is gone, a decision and an action item from a passage, one whose passage is not in its meeting,
and ones of the whole meeting.

Golden: the quote of every link, read before the upgrade with the old rule (the passage, its span,
or the range's passages joined with a space between the offsets) equals the quote the new reader
builds from the excerpt after it. Decisions and action items keep their passage as a one-part
excerpt. The downgrade puts each row back on its excerpt's first part: a two-part excerpt made
after the upgrade keeps only its first part, and links that then repeat a passage, type and target
keep the oldest.

Runs Alembic in a subprocess against the test database, so it changes schema shared by every test
and is marked ``serial``. The upgrade always ends at head, even when an assertion fails half-way.
Rows it inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "MEXC"
_LOGIN = "mig0133_author"
_GONE_CONVERSATION = 9_133_999
TEXTS = (
    "Good morning, everyone.",
    "The supplier moved the delivery to March.",
    "Then the launch moves too.",
    "We keep the beta on schedule.",
    "Agreed, thanks all.",
)
PASSAGES = [uuid.uuid4() for _ in TEXTS]
STRAY = uuid.uuid4()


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


async def _cleanup() -> None:
    project = await _execute("SELECT id FROM projects WHERE key = :key", key=_KEY)
    if project:
        await _execute("DELETE FROM conv.conversations WHERE project_id = :p", p=project[0][0])
    await _execute("DELETE FROM passage_links WHERE conversation_id = :c", c=_GONE_CONVERSATION)
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _seed() -> dict[str, int]:
    """The project, a user, a page, a meeting with its conversation and passages; their ids."""
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration excerpts', 'mexc', :key, 'mexc', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name, status, is_admin)"
        " VALUES (:login, 'mig0133@example.com', 'Author', 'active', false)",
        login=_LOGIN,
    )
    [(project_id,)] = await _execute("SELECT id FROM projects WHERE key = :key", key=_KEY)
    [(user_id,)] = await _execute("SELECT id FROM users WHERE login = :login", login=_LOGIN)
    await _execute("INSERT INTO wikis (project_id) VALUES (:p)", p=project_id)
    [(page_id,)] = await _execute(
        "INSERT INTO wiki_pages (wiki_id, title, slug) SELECT id, 'Launch', 'launch' FROM wikis"
        " WHERE project_id = :p RETURNING id",
        p=project_id,
    )
    [(conversation_id,)] = await _execute(
        "INSERT INTO conv.conversations (project_id, kind, number, title, access, lock_version)"
        " VALUES (:p, 'meeting', 1, 'Launch call', 'project', 1) RETURNING id",
        p=project_id,
    )
    for index, (passage_id, words) in enumerate(zip(PASSAGES, TEXTS, strict=True), start=1):
        await _execute(
            "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at,"
            " start_ms, text_origin, text, lock_version)"
            " VALUES ('meeting', :id, :c, :p, :n, :n, now(), :ms, 'transcription', :t, 1)",
            id=passage_id,
            c=conversation_id,
            p=project_id,
            n=index,
            ms=(index - 1) * 4000,
            t=words,
        )
    [(meeting_id,)] = await _execute(
        "INSERT INTO meetings (project_id, number, title, starts_at, lock_version, conversation_id)"
        " VALUES (:p, 1, 'Launch call', now(), 1, :c) RETURNING id",
        p=project_id,
        c=conversation_id,
    )
    return {
        "project": project_id,
        "user": user_id,
        "page": page_id,
        "conversation": conversation_id,
        "meeting": meeting_id,
    }


async def _link(
    ids: dict[str, int], first: int, last: int | None, span: tuple[int | None, int | None], **extra: object
) -> int:
    columns = {
        "conversation_id": extra.pop("conversation_id", ids["conversation"]),
        "passage_id": PASSAGES[first - 1],
        "passage_number": first,
        "end_passage_id": PASSAGES[last - 1] if last else None,
        "end_passage_number": last,
        "span_start": span[0],
        "span_end": span[1],
        "link_type": extra.pop("link_type", "discussed"),
        "target_wiki_page_id": ids["page"],
        "origin": "person",
        "created_by_id": ids["user"],
        **extra,
    }
    names = ", ".join(columns)
    values = ", ".join(f":{name}" for name in columns)
    [(link_id,)] = await _execute(f"INSERT INTO passage_links ({names}) VALUES ({values}) RETURNING id", **columns)
    return int(link_id)


async def _old_quotes() -> dict[int, str]:
    """Each link's words as the readers before excerpts cut them, by link id."""
    rows = await _execute(
        """
        SELECT l.id, string_agg(
            substr(p.text,
                   CASE WHEN p.id = l.passage_id THEN coalesce(l.span_start, 0) + 1 ELSE 1 END,
                   CASE WHEN p.id = coalesce(l.end_passage_id, l.passage_id) AND l.span_end IS NOT NULL
                        THEN l.span_end - CASE WHEN p.id = l.passage_id THEN coalesce(l.span_start, 0) ELSE 0 END
                        ELSE length(p.text) END),
            ' ' ORDER BY p.position)
        FROM passage_links l
        JOIN conv.passages p ON p.conversation_id = l.conversation_id
         AND p.position BETWEEN (SELECT position FROM conv.passages WHERE id = l.passage_id)
                            AND (SELECT position FROM conv.passages WHERE id = coalesce(l.end_passage_id, l.passage_id))
        GROUP BY l.id
        """
    )
    return {int(link_id): words for link_id, words in rows}


async def _new_quotes(link_ids: list[int]) -> dict[int, str]:
    from specivo.conversations import api as conversations
    from specivo.services.passage_link_reads import quote_text

    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with AsyncSession(engine) as session:
            rows = (
                await session.execute(
                    text("SELECT id, excerpt_id FROM passage_links WHERE id = ANY(:ids)"), {"ids": link_ids}
                )
            ).all()
            quotes = await conversations.excerpt_quotes(
                session, [row.excerpt_id for row in rows], conversations.KIND_MEETING, 10_000
            )
            return {int(row.id): quote_text(quotes[row.excerpt_id]) for row in rows}
    finally:
        await engine.dispose()


async def _parts_of(table: str, column: str, key: str, value: int) -> list[tuple]:
    return await _execute(
        f"SELECT p.position, p.passage_number, p.end_passage_number, p.span_start, p.span_end"
        f" FROM {table} t JOIN conv.excerpt_parts p ON p.excerpt_id = t.{column}"
        f" WHERE t.{key} = :v ORDER BY p.position",
        v=value,
    )


async def test_every_shape_becomes_an_excerpt_with_the_same_quote_and_comes_back() -> None:
    await _cleanup()
    _alembic("downgrade", "0132")
    try:
        ids = await _seed()
        link_ids = {
            "whole": await _link(ids, 2, None, (None, None)),
            "span": await _link(ids, 2, None, (4, 12), link_type="action_for"),
            "range": await _link(ids, 2, 4, (None, None), link_type="created_from"),
            "range_offsets": await _link(ids, 3, 5, (5, 6), span_dropped_at=None),
            "dropped": await _link(ids, 1, None, (None, None), span_dropped_at=datetime(2026, 12, 1, tzinfo=UTC)),
            "rule": await _link(ids, 4, None, (None, None), origin="rule", origin_detail="issue_key"),
            "rejected": await _link(
                ids,
                5,
                None,
                (None, None),
                origin="rule",
                origin_detail="issue_key",
                rejected_at=datetime(2026, 12, 2, tzinfo=UTC),
            ),
        }
        gone = await _link(ids, 1, None, (None, None), conversation_id=_GONE_CONVERSATION, link_type="action_for")
        before = await _old_quotes()
        for name, link_id in link_ids.items():
            assert before[link_id], name
        assert before[link_ids["span"]] == TEXTS[1][4:12]
        assert before[link_ids["range_offsets"]] == f"{TEXTS[2][5:]} {TEXTS[3]} {TEXTS[4][:6]}"

        await _execute(
            "INSERT INTO decisions (project_id, number, title, statement, author_id, origin, lock_version,"
            " source_meeting_id, source_passage_id) VALUES"
            " (:p, 1, 'Move the launch', 'The launch moves.', :u, 'person', 1, :m, :passage),"
            " (:p, 2, 'Stray', 'A passage of no meeting.', :u, 'person', 1, :m, :stray),"
            " (:p, 3, 'Whole meeting', 'Of the meeting.', :u, 'person', 1, :m, NULL)",
            p=ids["project"],
            u=ids["user"],
            m=ids["meeting"],
            passage=PASSAGES[2],
            stray=STRAY,
        )
        await _execute(
            "INSERT INTO meeting_action_items (meeting_id, project_id, text, source_passage_id, origin) VALUES"
            " (:m, :p, 'Tell the partners', :passage, 'person'), (:m, :p, 'Book the room', NULL, 'person')",
            m=ids["meeting"],
            p=ids["project"],
            passage=PASSAGES[3],
        )

        _alembic("upgrade", "0133")
        after = await _new_quotes(list(link_ids.values()))
        assert after == {link_id: before[link_id] for link_id in link_ids.values()}  # golden
        assert await _execute("SELECT 1 FROM passage_links WHERE id = :id", id=gone) == []
        rule = await _execute(
            "SELECT e.origin, e.origin_detail, e.created_by_id FROM passage_links l"
            " JOIN conv.excerpts e ON e.id = l.excerpt_id WHERE l.id = :id",
            id=link_ids["rule"],
        )
        assert rule == [("rule", "issue_key", ids["user"])]
        assert await _parts_of("passage_links", "excerpt_id", "id", link_ids["range_offsets"]) == [(1, 3, 5, 5, 6)]
        dropped = await _execute(
            "SELECT p.span_dropped_at IS NOT NULL FROM passage_links l JOIN conv.excerpt_parts p"
            " ON p.excerpt_id = l.excerpt_id WHERE l.id = :id",
            id=link_ids["dropped"],
        )
        assert dropped == [(True,)]
        decisions = await _execute(
            "SELECT number, source_excerpt_id IS NOT NULL FROM decisions WHERE project_id = :p ORDER BY number",
            p=ids["project"],
        )
        assert decisions == [(1, True), (2, False), (3, False)]
        assert await _parts_of("decisions", "source_excerpt_id", "number", 1) == [(1, 3, None, None, None)]
        items = await _execute(
            "SELECT text, excerpt_id IS NOT NULL FROM meeting_action_items WHERE project_id = :p ORDER BY text",
            p=ids["project"],
        )
        assert items == [("Book the room", False), ("Tell the partners", True)]

        # After the upgrade: a two-part excerpt, and a second link of the same start, type and target.
        [(excerpt_id,)] = await _execute(
            "INSERT INTO conv.excerpts (conversation_id, origin) VALUES (:c, 'person') RETURNING id",
            c=ids["conversation"],
        )
        await _execute(
            "INSERT INTO conv.excerpt_parts (excerpt_id, conversation_id, position, passage_id, passage_number)"
            " VALUES (:e, :c, 1, :a, 2), (:e, :c, 2, :b, 5)",
            e=excerpt_id,
            c=ids["conversation"],
            a=PASSAGES[1],
            b=PASSAGES[4],
        )
        [(two_parts,)] = await _execute(
            "INSERT INTO passage_links (conversation_id, excerpt_id, link_type, target_wiki_page_id, origin)"
            " VALUES (:c, :e, 'discussed', :w, 'person') RETURNING id",
            c=ids["conversation"],
            e=excerpt_id,
            w=ids["page"],
        )
        # A held link of p5 to the page the rejected rule suggestion of p5 points at: the held one stays.
        [(of_p5,)] = await _execute(
            "INSERT INTO conv.excerpts (conversation_id, origin) VALUES (:c, 'person') RETURNING id",
            c=ids["conversation"],
        )
        await _execute(
            "INSERT INTO conv.excerpt_parts (excerpt_id, conversation_id, position, passage_id, passage_number)"
            " VALUES (:e, :c, 1, :a, 5)",
            e=of_p5,
            c=ids["conversation"],
            a=PASSAGES[4],
        )
        [(held,)] = await _execute(
            "INSERT INTO passage_links (conversation_id, excerpt_id, link_type, target_wiki_page_id, origin)"
            " VALUES (:c, :e, 'discussed', :w, 'person') RETURNING id",
            c=ids["conversation"],
            e=of_p5,
            w=ids["page"],
        )
        await _execute(
            "UPDATE decisions SET source_excerpt_id = :e WHERE number = 3 AND project_id = :p",
            e=excerpt_id,
            p=ids["project"],
        )

        _alembic("downgrade", "0132")
        restored = {
            int(row[0]): tuple(row[1:])
            for row in await _execute(
                "SELECT id, passage_number, end_passage_number, span_start, span_end FROM passage_links"
                " WHERE conversation_id = :c",
                c=ids["conversation"],
            )
        }
        # The two-part link repeats the whole-passage link of p2 (same type and target): the older one stays.
        assert two_parts not in restored
        assert restored == {
            link_ids["whole"]: (2, None, None, None),
            link_ids["span"]: (2, None, 4, 12),
            link_ids["range"]: (2, 4, None, None),
            link_ids["range_offsets"]: (3, 5, 5, 6),
            link_ids["dropped"]: (1, None, None, None),
            link_ids["rule"]: (4, None, None, None),
            held: (5, None, None, None),  # kept over the older rejected suggestion of the same passage
        }
        kept = {name: link_id for name, link_id in link_ids.items() if name != "rejected"}
        assert {k: v for k, v in (await _old_quotes()).items() if k != held} == {
            link_id: before[link_id] for link_id in kept.values()
        }
        sources = await _execute(
            "SELECT number, source_passage_id FROM decisions WHERE project_id = :p ORDER BY number", p=ids["project"]
        )
        assert sources == [(1, PASSAGES[2]), (2, None), (3, PASSAGES[1])]  # the two-part excerpt: its first part
        items = await _execute(
            "SELECT text, source_passage_id FROM meeting_action_items WHERE project_id = :p ORDER BY text",
            p=ids["project"],
        )
        assert items == [("Book the room", None), ("Tell the partners", PASSAGES[3])]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
