"""Issue autocomplete: key prefixes by project key and number, subjects from three characters, exact key first.

Project ``AKA`` of the spend-report world holds issues 1 (public) and 2
(private, by ``mgr``); these tests add 3, 12, 21, 120 and 1234, by ``alice``.
``alice`` sees the public issues and her own private ones, ``dave`` is no
member, ``admin`` sees all.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.user import User
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.services.test_ai_spend_reports import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    world = await build_world(db_session, "ak")
    now = utcnow()
    template = world.public_issue
    # 12 is the oldest, so an exact match must be put first on purpose.
    for number, subject, age in (
        (3, "Rotate signing keys", 1),
        (12, "Quarterly report", 50),
        (21, "Report layout", 2),
        (120, "Export to CSV", 3),
        (1234, "Import from CSV", 4),
    ):
        world_issue = IssueFactory.build(
            project_id=world.p.id,
            project_key=world.p.key,
            sequence_number=number,
            tracker_id=template.tracker_id,
            status_id=template.status_id,
            priority_id=template.priority_id,
            author_id=world.alice.id,
            subject=subject,
            updated_at=now - timedelta(days=age),
        )
        db_session.add(world_issue)
    await db_session.commit()
    clear_role_cache(db_session)
    return world


async def _keys(db: AsyncSession, user: User, q: str, **kw: object) -> list[str]:
    clear_role_cache(db)
    return [row["key"] for row in await IssueService().autocomplete(db, q, user, limit=25, **kw)]  # type: ignore[arg-type]


@pytest.mark.parametrize("q", ["AKA-12", "aka-12", "Aka-12"])
async def test_a_key_matches_its_number_prefix_with_the_exact_key_first(
    db_session: AsyncSession, w: World, q: str
) -> None:
    assert await _keys(db_session, w.admin, q) == ["AKA-12", "AKA-120", "AKA-1234"]


async def test_a_bare_number_matches_that_number_in_any_project(db_session: AsyncSession, w: World) -> None:
    keys = await _keys(db_session, w.admin, "12")
    assert keys[0] == "AKA-12"
    assert set(keys) >= {"AKA-12", "AKA-120", "AKA-1234"}
    assert not {"AKA-1", "AKA-21", "AKA-3"} & set(keys)


async def test_a_project_key_lists_its_issues_newest_first(db_session: AsyncSession, w: World) -> None:
    by_dash = await _keys(db_session, w.admin, "AKA-")
    by_word = await _keys(db_session, w.admin, "aka")
    assert set(by_dash) == {"AKA-1", "AKA-2", "AKA-3", "AKA-12", "AKA-21", "AKA-120", "AKA-1234"}
    assert by_word == by_dash
    assert by_dash.index("AKA-3") < by_dash.index("AKA-21") < by_dash.index("AKA-120") < by_dash.index("AKA-12")


async def test_subjects_match_from_three_characters(db_session: AsyncSession, w: World) -> None:
    assert await _keys(db_session, w.admin, "csv") == ["AKA-120", "AKA-1234"]
    assert await _keys(db_session, w.admin, "port") == ["AKA-21", "AKA-120", "AKA-1234", "AKA-12"]
    assert await _keys(db_session, w.admin, "cs") == []
    assert await _keys(db_session, w.admin, "%%") == []


async def test_a_key_and_a_subject_both_match(db_session: AsyncSession, w: World) -> None:
    """Text that may be a key and is long enough matches subjects too (``Rotate`` / project ``ROT``)."""
    assert await _keys(db_session, w.admin, "rotate") == ["AKA-3"]


@pytest.mark.parametrize("q", ["ak", "AK", "aka"])
async def test_the_start_of_a_project_key_lists_its_projects_issues(db_session: AsyncSession, w: World, q: str) -> None:
    keys = await _keys(db_session, w.admin, q)
    assert set(keys) == {"AKA-1", "AKA-2", "AKA-3", "AKA-12", "AKA-21", "AKA-120", "AKA-1234"}


async def test_the_start_of_a_project_key_with_a_number(db_session: AsyncSession, w: World) -> None:
    """``AK-12`` combines the key prefix (AKA, AKB) with the number prefix; no exact key, so newest first."""
    assert await _keys(db_session, w.admin, "ak-12") == ["AKA-120", "AKA-1234", "AKA-12"]
    assert await _keys(db_session, w.alice, "AK-2") == ["AKA-21"]


@pytest.mark.parametrize("q", ["٠", "٠٠", "０", "AKA-０", "AKA-" + "1" * 5000])
async def test_odd_digits_answer_without_matching_a_key(db_session: AsyncSession, w: World, q: str) -> None:
    assert await _keys(db_session, w.admin, q) == []


async def test_a_leading_zero_or_an_unknown_project_matches_no_key(db_session: AsyncSession, w: World) -> None:
    assert await _keys(db_session, w.admin, "AKA-012") == []
    assert await _keys(db_session, w.admin, "NOPE-12") == []


async def test_visibility_is_unchanged(db_session: AsyncSession, w: World) -> None:
    """``alice`` does not see mgr's private AKA-2; ``dave`` sees nothing of AKA."""
    assert await _keys(db_session, w.admin, "AKA-2") == ["AKA-2", "AKA-21"]
    assert await _keys(db_session, w.alice, "AKA-2") == ["AKA-21"]
    assert await _keys(db_session, w.alice, "AKA-1") == ["AKA-1", "AKA-120", "AKA-1234", "AKA-12"]
    assert await _keys(db_session, w.dave, "AKA-") == []
    assert await _keys(db_session, w.dave, "csv") == []


async def test_a_picker_narrowed_to_projects_still_lists_recent_issues_without_text(
    db_session: AsyncSession, w: World
) -> None:
    keys = await _keys(db_session, w.admin, "", project_keys={"AKA"})
    assert set(keys[:2]) == {"AKA-1", "AKA-2"}
    assert keys[2:] == ["AKA-3", "AKA-21", "AKA-120", "AKA-1234", "AKA-12"]
    assert await _keys(db_session, w.admin, "AKA-12", project_keys={"AKB"}) == []
    assert await _keys(db_session, w.admin, "AKA-12", module_gate=True) == ["AKA-12", "AKA-120", "AKA-1234"]


async def test_the_module_gate_keeps_the_same_matching(db_session: AsyncSession, w: World) -> None:
    assert await _keys(db_session, w.alice, "csv", module_gate=True) == ["AKA-120", "AKA-1234"]
    assert await _keys(db_session, w.alice, "AKA-2", module_gate=True) == ["AKA-21"]
