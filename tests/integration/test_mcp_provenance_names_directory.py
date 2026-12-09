"""Provenance names in the MCP reads follow the user directory (``specivo_get_links``, ``specivo_decisions``).

The world of ``test_provenance_names_directory``: a stranger only in the
hidden project recorded decisions and links. A reader with a restricted
directory, and an agent whose person has one, are told "a person"; an
unrestricted member is told the login.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.knowledge import specivo_decisions
from specivo.mcp.register.links import specivo_get_links
from tests.integration.mcp_meeting_world import call, use_test_session  # noqa: F401
from tests.integration.test_provenance_names_directory import Setup, build_setup, restrict_recorder

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

STRANGER = "pvm_stranger"


@pytest.fixture
async def setup(db_session: AsyncSession) -> Setup:
    return await build_setup(db_session, "PVM")


async def _reads(setup: Setup, who: str) -> list[str]:
    w = setup.world
    return [
        await call(w, who, specivo_get_links, ref=w.ref("open"), format="compact"),
        await call(w, who, specivo_get_links, ref=w.ref("open"), types=["assigned_to", "typed_link"]),
        await call(w, who, specivo_decisions, project_key=w.prefix, op="get", number=setup.by_person.number),
        await call(w, who, specivo_decisions, project_key=w.prefix, op="get", number=setup.for_person.number),
    ]


def _told_a_person(texts: list[str]) -> None:
    for text in texts:
        assert STRANGER not in text
        assert "PVM Stranger" not in text
    _compact, full, by_person, for_person = texts
    assert '"by": "a person"' in full
    assert '"confirmed_by": "a person"' in full
    assert "Recorded by a person" in by_person
    assert "Deciders: a person" in by_person
    assert "Recorded by pvm_loner on behalf of a person" in for_person


async def test_a_restricted_reader_is_told_a_person(setup: Setup) -> None:
    _told_a_person(await _reads(setup, "reader"))


async def test_an_unrestricted_member_is_told_the_login(setup: Setup) -> None:
    _compact, full, by_person, for_person = await _reads(setup, "manager")
    assert f"user:{STRANGER}" in full
    assert f"Recorded by {STRANGER}" in by_person
    assert f"on behalf of {STRANGER}" in for_person


async def test_an_agent_is_held_to_its_persons_directory(setup: Setup, db_session: AsyncSession) -> None:
    await restrict_recorder(db_session, setup.world)
    _told_a_person(await _reads(setup, "agent_for_recorder"))
