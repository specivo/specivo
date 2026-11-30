"""JournalService.page_for_issue: one page of an issue's activity, the same page a slice of the whole list gives."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.journal import Journal
from specivo.services.journal_service import JournalService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = JournalService()
T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def feed(db_session: AsyncSession) -> dict:
    """An issue with 23 journals, every fifth one private (two of those by the reader), some sharing a timestamp."""
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(), PriorityFactory.build()
    project = ProjectFactory.build(key="JPAGE", identifier="jpage")
    author, reader = UserFactory.build(login="jpage_author"), UserFactory.build(login="jpage_reader")
    db_session.add_all([tracker, status, priority, project, author, reader])
    await db_session.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=author.id,
    )
    empty = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=2,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=author.id,
    )
    db_session.add_all([issue, empty])
    await db_session.flush()
    for n in range(23):
        private = n % 5 == 0
        db_session.add(
            Journal(
                issue_id=issue.id,
                project_id=project.id,
                user_id=reader.id if private and n % 2 == 0 else author.id,
                notes=f"Entry {n}",
                sequence=n + 1,
                is_private=private,
                # Pairs share a timestamp, so the order falls back to the id.
                created_at=T0 + timedelta(minutes=n // 2),
            )
        )
    await db_session.commit()
    return {"issue": issue, "empty": empty, "reader": reader}


@pytest.mark.parametrize("include_private", [True, False])
@pytest.mark.parametrize("per_page", [5, 10, 25])
async def test_every_page_matches_a_slice_of_the_whole_list(
    db_session: AsyncSession, feed: dict, include_private: bool, per_page: int
) -> None:
    issue, reader = feed["issue"], feed["reader"]
    everything = await _svc.list_for_issue(db_session, issue.id, include_private, own_private_of=reader.id)
    total_pages = max(1, -(-len(everything) // per_page))
    for page in range(1, total_pages + 1):
        got = await _svc.page_for_issue(
            db_session,
            issue.id,
            per_page=per_page,
            page=page,
            include_private=include_private,
            own_private_of=reader.id,
        )
        assert [j.id for j in got.journals] == [j.id for j in everything[(page - 1) * per_page : page * per_page]]
        assert (got.total, got.page, got.total_pages) == (len(everything), page, total_pages)
        assert got.newest_at == everything[-1].created_at


@pytest.mark.parametrize("page", [None, 99])
async def test_no_page_or_one_past_the_end_is_the_last_page(db_session: AsyncSession, feed: dict, page) -> None:
    issue, reader = feed["issue"], feed["reader"]
    everything = await _svc.list_for_issue(db_session, issue.id, True, own_private_of=reader.id)
    got = await _svc.page_for_issue(
        db_session, issue.id, per_page=10, page=page, include_private=True, own_private_of=reader.id
    )
    assert [j.id for j in got.journals] == [j.id for j in everything[20:]]
    assert (got.total, got.page, got.total_pages) == (23, 3, 3)


async def test_details_and_authors_are_loaded(db_session: AsyncSession, feed: dict) -> None:
    got = await _svc.page_for_issue(db_session, feed["issue"].id, per_page=10)
    assert all(j.user is not None and j.details == [] for j in got.journals)


async def test_an_issue_without_journals(db_session: AsyncSession, feed: dict) -> None:
    got = await _svc.page_for_issue(db_session, feed["empty"].id, per_page=10)
    assert (got.journals, got.total, got.page, got.total_pages, got.newest_at) == ([], 0, 1, 1, None)
