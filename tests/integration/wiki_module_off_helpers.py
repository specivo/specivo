"""Shared setup for the "wiki module off" read-path tests.

Not a test module (no ``test_`` prefix): the parallel module and the serial
MCP module import it, so both exercise the same world.

Project A (``world.home``) and project B (``world.hidden``) both start with the
wiki module on, a page each that matches ``TERM``, and an unresolved wiki link
in each page. The reader holds ``view_issues`` and ``view_wiki`` in both. Tests
switch A's wiki off with :func:`wiki_off` and check that A's title, slug,
snippet phrase and missing-link target are gone, while B's stay.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import EnabledModule, Project
from specivo.models.search import EmbeddingModel
from specivo.models.wiki import WikiPage
from specivo.services.embedding_service import EmbeddingService
from tests.integration.link_graph_helpers import World, build_world, grant, page, rebuild
from tests.integration.vector_storage import ensure_storage

#: The search term; both pages match it, nothing else in the database does.
TERM = "quillwort"

A_TITLE = "Larkspur Alpha Ledger"
A_SLUG = "larkspur-alpha-ledger"
#: A phrase only A's body holds: it must never show up in a snippet once A's wiki is off.
A_PHRASE = "marmalade"
A_MISSING = "Nowhere Alpha"

B_TITLE = "Larkspur Beta Ledger"
B_PHRASE = "harbour"
B_MISSING = "Nowhere Beta"


@dataclass
class WikiWorld:
    world: World
    a_page: WikiPage
    b_page: WikiPage

    @property
    def a(self) -> Project:
        return self.world.home

    @property
    def b(self) -> Project:
        return self.world.hidden


def a_leaks(text: str) -> list[str]:
    """The pieces of A's page found in *text*: title, slug, body phrase, missing-link target."""
    lowered = text.lower()
    return [s for s in (A_TITLE, A_SLUG, A_PHRASE, A_MISSING) if s.lower() in lowered]


async def use_mock_embeddings(db: AsyncSession) -> EmbeddingModel:
    """Make a mock model the only default, so semantic search runs in process."""
    await db.execute(update(EmbeddingModel).where(EmbeddingModel.is_default.is_(True)).values(is_default=False))
    model = EmbeddingModel(
        name="wiki-module-off-mock", provider="mock", model_name="mock-1536", dimensions=1536, is_default=True
    )
    db.add(model)
    await db.commit()
    await ensure_storage(db, model)
    return model


async def build_wiki_world(db: AsyncSession, prefix: str) -> WikiWorld:
    """Two projects with the wiki on, a matching page each (indexed, embedded, links rebuilt)."""
    world = await build_world(db, prefix)
    await grant(db, world.reader, world.hidden, ["view_issues", "view_wiki", "add_issue_notes"])
    await use_mock_embeddings(db)
    a_page = await page(
        db, world, world.home, A_TITLE, f"The {TERM} cadence keeps the {A_PHRASE} close. See [[{A_MISSING}]]."
    )
    b_page = await page(
        db, world, world.hidden, B_TITLE, f"The {TERM} cadence keeps the {B_PHRASE} close. See [[{B_MISSING}]]."
    )
    for created in (a_page, b_page):
        await EmbeddingService().index_source(db, "wiki_page", created.id)
    await db.commit()
    await rebuild(db, a_page, b_page)
    return WikiWorld(world, a_page, b_page)


async def wiki_off(db: AsyncSession, project: Project) -> None:
    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == project.id, EnabledModule.name == "wiki"))
    await db.commit()


async def wiki_on(db: AsyncSession, project: Project) -> None:
    present = await db.scalar(
        select(EnabledModule.id).where(EnabledModule.project_id == project.id, EnabledModule.name == "wiki")
    )
    if present is None:
        db.add(EnabledModule(project_id=project.id, name="wiki"))
        await db.commit()
