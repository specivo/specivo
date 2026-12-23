"""Context pack follow-ups, service and database: lazy excerpt bodies, as_of texts of issues, people as_of.

Built on the cast of ``test_context_pack`` (project ``CPF``, Alex may edit,
Priya may only read, no embedding model).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import parse_window
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.relation import IssueRelation
from specivo.models.search import EmbeddingModel
from specivo.services import context_pack, context_pack_bodies
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.link_graph_helpers import issue
from tests.integration.link_review_helpers import Cast, build_cast

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
THEN = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture
async def cast(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Cast:
    for model in (await db_session.execute(select(EmbeddingModel).where(EmbeddingModel.is_default))).scalars():
        model.is_default = False
    await db_session.flush()

    async def _no_model_call(*_args, **_kwargs):
        raise AssertionError("the context pack never calls an embedding model")

    monkeypatch.setattr("specivo.services.embedding_service.EmbeddingService.generate_embedding", _no_model_call)
    return await build_cast(db_session, "CPF")


async def _relate(db: AsyncSession, cast: Cast, source: Issue, target: Issue) -> None:
    db.add(
        IssueRelation(
            issue_from_id=source.id,
            issue_to_id=target.id,
            relation_type="relates",
            origin="person",
            created_by_id=cast.alex.id,
        )
    )
    await db.commit()


async def _pack(db: AsyncSession, cast: Cast, ref: str, **kwargs) -> dict:
    return (await context_pack.build(db, cast.priya, ref, now=NOW, **kwargs)).as_dict()


def _section(data: dict, name: str) -> dict:
    return next(s for s in data["sections"] if s["name"] == name)


# -- lazy excerpt bodies -------------------------------------------------------------


async def test_bodies_are_read_only_for_the_lines_a_section_may_keep(db_session, cast, monkeypatch):
    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Root of many")
    for number in range(60):
        other = await issue(db_session, world, home, f"Neighbour {number}", f"Body of neighbour {number}.")
        await _relate(db_session, cast, root, other)

    read: list[tuple[str, int]] = []
    original = context_pack_bodies.load_texts

    async def _spy(session, nodes, **kwargs):
        read.extend(nodes)
        return await original(session, nodes, **kwargs)

    monkeypatch.setattr(context_pack_bodies, "load_texts", _spy)
    with recorded_statements(db_session) as statements:
        data = await _pack(db_session, cast, root.display_key, budget_tokens=20_000)

    issues = _section(data, "issues")
    assert len(issues["items"]) == 25 and issues["omitted"] == 35
    assert all(item["excerpt"].startswith("Body of neighbour") for item in issues["items"])
    # One batch: the section filled its item limit with the first 25 lines it read.
    assert len(read) == 25 and len(set(read)) == 25
    description_reads = [s for s in statements if "left(issues.description" in s]
    assert len(description_reads) == 1


async def test_an_unread_line_counts_as_omitted_and_the_pack_stays_in_budget(db_session, cast):
    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Root of long ones")
    for number in range(60):
        other = await issue(db_session, world, home, f"Long {number}", "Long words. " * 60)
        await _relate(db_session, cast, root, other)

    data = await _pack(db_session, cast, root.display_key, budget_tokens=500, sections=["issues"])
    issues = _section(data, "issues")
    assert issues["items"] and len(issues["items"]) + issues["omitted"] == 60
    assert data["used_tokens"] <= 500


# -- as_of text of an issue ----------------------------------------------------------


#: A field change of a history entry: the field, its old value and its new one.
Change = tuple[str, str | None, str]


async def _history(
    db: AsyncSession, cast: Cast, on: Issue, at: datetime, change: Change, *, private: bool = False
) -> None:
    """A history entry of *on* at *at* holding *change*; a private one carries a note, as only notes are private."""
    field, old, new = change
    last = await db.scalar(select(func.max(Journal.sequence)).where(Journal.issue_id == on.id))
    journal = Journal(
        issue_id=on.id,
        project_id=on.project_id,
        user_id=cast.world.admin.id,
        notes="Private note." if private else None,
        is_private=private,
        sequence=(last or 0) + 1,
    )
    db.add(journal)
    await db.flush()
    db.add(JournalDetail(journal_id=journal.id, property="attr", prop_key=field, old_value=old, new_value=new))
    await db.flush()
    await db.execute(update(Journal).where(Journal.id == journal.id).values(created_at=at))
    await db.commit()


async def test_as_of_quotes_an_issue_as_its_visible_history_had_it(db_session, cast):
    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Root then")
    other = await issue(db_session, world, home, "Changed since", "Early words.")
    await _relate(db_session, cast, root, other)
    await _history(
        db_session, cast, other, datetime(2020, 6, 1, tzinfo=UTC), ("description", "Early words.", "Middle words.")
    )
    await _history(
        db_session,
        cast,
        other,
        datetime(2020, 9, 1, tzinfo=UTC),
        ("description", "Middle words.", "PRIVATETEXT words."),
        private=True,
    )
    await _history(
        db_session, cast, other, datetime(2022, 1, 1, tzinfo=UTC), ("description", "Middle words.", "LATERTEXT words.")
    )
    other.description = "LATERTEXT words."
    await db_session.commit()
    await db_session.execute(update(Issue).where(Issue.id.in_([root.id, other.id])).values(created_at=THEN))
    await db_session.execute(
        update(IssueRelation).where(IssueRelation.issue_from_id == root.id).values(created_at=THEN)
    )
    await db_session.commit()

    then = await _pack(db_session, cast, root.display_key, window=parse_window(as_of="2021-01-01"))
    [line] = _section(then, "issues")["items"]
    assert line["ref"] == other.display_key and line["excerpt"] == "Middle words."
    text = json.dumps(then)
    assert "PRIVATETEXT" not in text and "LATERTEXT" not in text

    earlier = await _pack(db_session, cast, root.display_key, window=parse_window(as_of="2020-03-01"))
    assert [item["excerpt"] for item in _section(earlier, "issues")["items"]] == [""]  # no change by then

    now = await _pack(db_session, cast, root.display_key)
    assert [item["excerpt"] for item in _section(now, "issues")["items"]] == ["LATERTEXT words."]


# -- people as_of --------------------------------------------------------------------


async def test_people_of_an_as_of_pack_are_those_of_then(db_session, cast):
    world, home = cast.world, cast.world.home
    home.settings = {**home.settings, "graph_people_edges": ["author"]}
    await db_session.commit()
    root = await issue(db_session, world, home, "Root assigned later")
    root.assigned_to_id = cast.alex.id
    root.author_id = cast.priya.id
    await db_session.commit()
    await _history(
        db_session, cast, root, datetime(2022, 1, 1, tzinfo=UTC), ("assigned_to_id", None, str(cast.alex.id))
    )
    await db_session.execute(update(Issue).where(Issue.id == root.id).values(created_at=THEN))
    await db_session.commit()

    now = await _pack(db_session, cast, root.display_key)
    assert [p["ref"] for p in _section(now, "people")["items"]] == [
        f"user:{cast.alex.login}",
        f"user:{cast.priya.login}",
    ]

    then = await _pack(db_session, cast, root.display_key, window=parse_window(as_of="2021-01-01"))
    assert [p["ref"] for p in _section(then, "people")["items"]] == [f"user:{cast.priya.login}"]


async def test_as_of_quotes_the_replaced_text_when_the_baseline_holds_a_later_one(db_session, cast):
    # An import writes the creation baseline with the source's current text; the next change knows what it replaced.
    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Root of an import")
    other = await issue(db_session, world, home, "Imported", "Final words.")
    await _relate(db_session, cast, root, other)
    await db_session.execute(
        update(Journal).where(Journal.issue_id == other.id).values(created_at=datetime(2020, 1, 2, tzinfo=UTC))
    )
    await _history(
        db_session, cast, other, datetime(2022, 1, 1, tzinfo=UTC), ("description", "First words.", "Final words.")
    )
    await db_session.execute(update(Issue).where(Issue.id.in_([root.id, other.id])).values(created_at=THEN))
    await db_session.execute(
        update(IssueRelation).where(IssueRelation.issue_from_id == root.id).values(created_at=THEN)
    )
    await db_session.commit()

    then = await _pack(db_session, cast, root.display_key, window=parse_window(as_of="2021-01-01"))
    assert [item["excerpt"] for item in _section(then, "issues")["items"]] == ["First words."]
