"""Files on a wiki page and on a wiki comment, for the wiki file rule tests (REST, web and MCP).

Not a test module. Built on ``meeting_world`` and ``ref_leaves``: project ``<P>`` has a wiki page with a
file and a comment with a file, and the open issue links to both files in its description, so the link graph
of the issue shows them as nodes. The bytes of every file are on disk, so a 404 from a download can only
come from the visibility check.

``switch`` puts the world in one of the states the rule knows: ``on`` (the wiki is on and the page live),
``wiki_off`` (the wiki module switched off) or ``trashed`` (the page in the trash).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import and_, delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import EnabledModule
from specivo.services import attachment_service as attachment_module
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from specivo.testing.factories.meeting import add_meeting
from tests.integration.link_graph_helpers import rebuild
from tests.integration.meeting_world import World, add_issue, build_world
from tests.integration.ref_leaves import Leaves, add_leaves

STATES = ("on", "wiki_off", "trashed")
#: Who reads: a global administrator (no membership) and a member whose role grants everything (``*``).
READERS = ("admin", "manager")


@dataclass
class WikiFiles:
    world: World
    leaves: Leaves

    @property
    def issue_key(self) -> str:
        return self.world.issues["open"].display_key

    def names(self) -> dict[str, str]:
        """The file names of the page's and the comment's file (what the link graph shows of a file node)."""
        return {"on_page": self.leaves.on_page.filename, "on_wiki_comment": self.leaves.on_wiki_comment.filename}

    def file_id(self, name: str) -> int:
        return int(getattr(self.leaves, name).id)


async def build_wiki_files(db: AsyncSession, prefix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WikiFiles:
    world = await build_world(db, prefix)
    await add_issue(db, world, "open")
    await add_issue(db, world, "private", private_by="author")
    meeting = await add_meeting(db, project_id=world.project.id, number=1, author_id=world.user("author").id)
    leaves = await add_leaves(db, world, meeting)
    monkeypatch.setattr(attachment_module, "_upload_dir", tmp_path)
    for name in ("on_issue", "on_page", "on_wiki_comment"):
        (tmp_path / getattr(leaves, name).disk_filename).write_bytes(b"leaf")
    issue = world.issues["open"]
    issue.description = (
        f"See [the page file](/attachments/{leaves.on_page.id}/) and "
        f"[the comment file](/attachments/{leaves.on_wiki_comment.id}/) and "
        f"[the issue file](/attachments/{leaves.on_issue.id}/)."
    )
    await db.commit()
    await rebuild(db, issue)
    return WikiFiles(world, leaves)


async def switch(db: AsyncSession, files: WikiFiles, state: str) -> None:
    """Put the world in *state* (module docstring)."""
    project = files.world.project
    if state == "wiki_off":
        wiki = and_(EnabledModule.project_id == project.id, EnabledModule.name == "wiki")
        await db.execute(delete(EnabledModule).where(wiki))
    elif state == "trashed":
        await WikiService().delete_page(db, files.leaves.page.id, files.world.user("admin"))
    await db.commit()
    clear_role_cache(db)


def expected(reader: str, state: str) -> set[str]:
    """The wiki files *reader* may open in *state*: the comment's file is the administrator's only, both need
    a live page in a readable wiki."""
    if state != "on":
        return set()
    return {"on_page", "on_wiki_comment"} if reader == "admin" else {"on_page"}


__all__ = ["READERS", "STATES", "WikiFiles", "build_wiki_files", "expected", "switch"]
