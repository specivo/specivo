"""Every task and command that writes links sets its acting principal itself.

Outside a request nobody is signed in, so a write whose task set no principal
would be stored as ``unknown`` (``provenance.stamp``). Each entry point binds
one: the manual concept run acts for whoever asked, the sweep and the command
line are autonomous, and the link rebuild (task, backfill and command line)
runs autonomously. Text links never name a creator either way.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.cli import extract_concepts as extract_cli
from specivo.models.concept import ConceptMention
from specivo.models.entity_link import EntityLink
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.ai_provider_service import AiProviderService
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.link_graph_admin_service import run_full_rebuild
from specivo.tasks import concepts as concept_tasks
from specivo.tasks import entity_links as link_tasks
from tests.integration.concept_helpers import FakeModel, _no_queued_extraction, concept, enable
from tests.integration.link_graph_helpers import World, build_world, issue
from tests.integration.link_suggestion_helpers import add_permission

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

assert _no_queued_extraction  # the autouse fixture, imported to be active here

AUTONOMOUS = ActingPrincipal(actor_id=None, autonomous=True)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "LPE")


@pytest.fixture
def on_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> FakeModel:
    """Run tasks and commands on the test's session, with a fake model in place of the provider's client."""

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(concept_tasks, "task_session", session)
    monkeypatch.setattr("specivo.tasks._async.task_session", session)
    monkeypatch.setattr("specivo.core.database.get_session_factory", lambda: session)
    fake = FakeModel(answers={"Ledger": [concept("Ledger", "Ledger")]})
    monkeypatch.setattr(AiProviderService, "client_for", staticmethod(lambda row: fake))
    return fake


@pytest.fixture
def principals_seen(monkeypatch: pytest.MonkeyPatch) -> list[ActingPrincipal | None]:
    """The acting principal each link rebuild ran under."""
    seen: list[ActingPrincipal | None] = []
    rebuild = EntityLinkService.rebuild_sources

    async def recording(self, session, sources, **kwargs):
        seen.append(acting_principal.current())
        return await rebuild(self, session, sources, **kwargs)

    monkeypatch.setattr(EntityLinkService, "rebuild_sources", recording)
    return seen


async def _mention(db: AsyncSession) -> ConceptMention:
    db.expire_all()
    return (await db.execute(select(ConceptMention))).scalars().one()


class TestConceptExtraction:
    async def test_a_manual_run_acts_for_who_asked(self, db_session, world, on_test_session):
        await enable(db_session, world.home, world.admin)
        await add_permission(db_session, world.reader, world.home, "manage_project")  # who may start a run
        await issue(db_session, world, world.home, "Ledger rewrite")

        # What POST .../concept-extraction/run/ queues: the task with the asking user.
        reader_id = world.reader.id
        result = await concept_tasks._extract_async(world.home.id, reader_id)
        assert result["mentions"] == 1
        mention = await _mention(db_session)
        assert (mention.origin, mention.created_by_id) == ("llm", None)
        assert (mention.created_on_behalf_of_id, mention.created_autonomous) == (reader_id, False)
        assert acting_principal.current() is None

    async def test_the_sweep_s_run_is_autonomous(self, db_session, world, on_test_session):
        await enable(db_session, world.home, world.admin)
        await issue(db_session, world, world.home, "Ledger rewrite")

        # What the sweep queues: the task with no user.
        await concept_tasks._extract_async(world.home.id)
        mention = await _mention(db_session)
        assert (mention.origin, mention.created_on_behalf_of_id, mention.created_autonomous) == ("llm", None, True)
        assert acting_principal.current() is None

    async def test_the_command_line_run_is_autonomous(self, db_session, world, on_test_session):
        await enable(db_session, world.home, world.admin)
        await issue(db_session, world, world.home, "Ledger rewrite")

        assert await extract_cli._main(world.home.key, None) == 0
        mention = await _mention(db_session)
        assert (mention.origin, mention.created_on_behalf_of_id, mention.created_autonomous) == ("llm", None, True)
        assert acting_principal.current() is None


class TestLinkRebuild:
    async def test_the_full_rebuild_runs_autonomously(self, db_session, world, principals_seen):
        first = await issue(db_session, world, world.home, "First")
        await issue(db_session, world, world.home, "Second", f"After {first.display_key}")
        factory = async_sessionmaker(
            bind=db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )

        await run_full_rebuild(factory, world.home.id, triggered_by="lpe_admin")
        assert principals_seen and set(principals_seen) == {AUTONOMOUS}
        link = (await db_session.execute(select(EntityLink))).scalars().one()
        assert (link.origin, link.created_by_id, link.created_autonomous) == ("text", None, False)
        assert acting_principal.current() is None

    async def test_the_rebuild_after_a_commit_runs_autonomously(
        self, db_session, world, on_test_session, principals_seen
    ):
        first = await issue(db_session, world, world.home, "First")
        second = await issue(db_session, world, world.home, "Second", f"After {first.display_key}")

        assert await link_tasks._rebuild_async([("issue", second.id)]) == []
        assert principals_seen == [AUTONOMOUS]
        assert acting_principal.current() is None
