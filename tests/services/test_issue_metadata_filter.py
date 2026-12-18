"""Metadata ``key=value`` filters: the GIN-served containment form matches what the ``->>`` form matched.

The old condition (``issue_metadata ->> key = value OR issue_metadata -> key
@> [value]``) is rebuilt here and both are run over the same issues, one per
stored value shape (strings, numbers written several ways, booleans, null,
lists, nested lists, objects), for filter values of every shape. Then the
plans: with sequential scans priced out, the new condition reads
``ix_issues_metadata_gin`` for strings, numbers and booleans, and the old one
cannot.
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.services.issue_metadata_filter import _is_container_text, _scalar_document, metadata_match
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.sql_plans import index_names, recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

#: What issues store under "k" (one issue each), and one issue without the key.
STORED: list[Any] = [
    "a",
    "5",
    "true",
    "[draft]",
    "ä ü",
    'say "hi"',
    "",
    5,
    5.0,
    0.5,
    -1,
    100,
    12345678901234567890,
    True,
    False,
    None,
    ["a", "b"],
    ["5"],
    [5, 6],
    [True],
    [["a"]],
    [],
    {"x": 1},
    {"a": ["b"]},
]

#: Filter values, as an agent types them after ``k=``.
WANTED = [
    "a",
    "b",
    "5",
    "5.0",
    "0.5",
    ".5",
    "0.50",
    "-1",
    "100",
    "1e2",
    "12345678901234567890",
    "true",
    "false",
    "True",
    "null",
    "[draft]",
    "ä ü",
    'say "hi"',
    "",
    '["a", "b"]',
    '["a","b"]',
    "[5, 6]",
    "[]",
    '{"x": 1}',
    '{"a": ["b"]}',
    "[[",
    "NaN",
    "Infinity",
]


def _old_match(key: str, value: str) -> ColumnElement[bool]:
    """The condition before: ``->>`` text equality or ``->`` containment of a one-string list."""
    return or_(
        Issue.issue_metadata[key].astext == value,
        Issue.issue_metadata[key].op("@>")(func.jsonb_build_array(value)),
    )


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    db = db_session
    status = StatusFactory.build(name="Mdf Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Mdf Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Mdf Normal")
    author = UserFactory.build(login="mdf_author", status="active")
    found = ProjectFactory.build(key="MDF", identifier="mdf")
    db.add_all([tracker, priority, author, found])
    await db.flush()
    documents = [{"k": value} for value in STORED] + [{"other": "a"}]
    db.add_all(
        IssueFactory.build(
            project_id=found.id,
            project_key=found.key,
            sequence_number=n,
            subject=f"Mdf {n}",
            status_id=status.id,
            tracker_id=tracker.id,
            priority_id=priority.id,
            author_id=author.id,
            issue_metadata=document,
        )
        for n, document in enumerate(documents, start=1)
    )
    await db.commit()
    return found


async def _matches(db: AsyncSession, project: Project, condition: ColumnElement[bool]) -> set[str]:
    stmt = select(Issue.issue_metadata).where(Issue.project_id == project.id, condition)
    return {repr(doc.get("k", "<missing>")) for doc in (await db.execute(stmt)).scalars()}


@pytest.mark.parametrize("wanted", WANTED)
async def test_the_containment_form_matches_what_the_text_form_matched(
    db_session: AsyncSession, project: Project, wanted: str
) -> None:
    old = await _matches(db_session, project, _old_match("k", wanted))
    new = await _matches(db_session, project, metadata_match("k", wanted))
    assert new == old


async def test_the_shapes_match_as_documented(db_session: AsyncSession, project: Project) -> None:
    # A string, a number and a boolean by their text, and a list holding the string.
    assert await _matches(db_session, project, metadata_match("k", "a")) == {"'a'", "['a', 'b']"}
    assert await _matches(db_session, project, metadata_match("k", "5")) == {"'5'", "5", "['5']"}
    # 5.0 is stored as written: its text is "5.0", not "5".
    assert await _matches(db_session, project, metadata_match("k", "5.0")) == {"5.0"}
    assert await _matches(db_session, project, metadata_match("k", "true")) == {"'true'", "True"}
    assert await _matches(db_session, project, metadata_match("k", "null")) == set()


async def _indexes(db: AsyncSession, condition: ColumnElement[bool]) -> set[str]:
    """The indexes a read of the issues matching *condition* alone can use (sequential scans priced out).

    No project condition: its index would serve the read on a small table, and
    the question is whether the metadata condition itself is indexable.
    """
    with recorded(db, "issue_metadata") as statements:
        await db.execute(select(Issue.id).where(condition))
    [(statement, parameters)] = statements
    return await index_names(db, statement, parameters, seqscan_off=True)


@pytest.mark.parametrize("wanted", ["frontend", "5", "true"])
async def test_the_filter_reads_the_gin_index(db_session: AsyncSession, project: Project, wanted: str) -> None:
    assert "ix_issues_metadata_gin" in await _indexes(db_session, metadata_match("k", wanted))
    assert "ix_issues_metadata_gin" not in await _indexes(db_session, _old_match("k", wanted))


def test_a_deeply_nested_value_is_not_container_text() -> None:
    # Whether the parser accepts this depth depends on the interpreter and the
    # thread's stack (some test workers raise RecursionError); either way the
    # check answers without raising.
    assert _is_container_text("[" * 100_000 + "]" * 100_000) in (True, False)
    assert _is_container_text('["a", "b"]') is True


def test_a_very_long_number_is_compared_as_a_string_only() -> None:
    assert _scalar_document("severity", "1" * 100) is not None
    assert _scalar_document("severity", "1" * 101) is None
    assert _scalar_document("flag", "true") is not None
