"""A wiki file (on a page or on a page's comment) is readable only while its page is live and its wiki readable.

The rule (``wiki_read_rule``) binds administrators too, and a wiki comment's file is the administrators' only.
It holds for the download (REST with an API key, and the browser session the web pages use) and for the link
graph (REST here, MCP in ``test_mcp_wiki_file_access``), as it does for the ref check. Each state is checked
as a global administrator and as a member whose role grants everything; the issue's own file is the control
that the reader still reads the rest of the project.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.attachment_service import AttachmentService
from tests.integration.link_review_helpers import use_browser
from tests.integration.meeting_world import call
from tests.integration.wiki_file_world import (
    READERS,
    STATES,
    WikiFiles,
    build_wiki_files,
    expected,
    switch,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

WIKI_FILES = ("on_page", "on_wiki_comment")


@pytest.fixture
async def files(db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WikiFiles:
    return await build_wiki_files(db_session, "WFA", tmp_path, monkeypatch)


def _download(files: WikiFiles, name: str) -> str:
    return f"/api/v1/attachments/{files.file_id(name)}/download/"


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("reader", READERS)
async def test_rest_download_follows_the_page_and_the_wiki(
    client: AsyncClient, db_session: AsyncSession, files: WikiFiles, reader: str, state: str
) -> None:
    await switch(db_session, files, state)
    codes = {
        name: (await call(client, files.world, reader, "GET", _download(files, name))).status_code
        for name in (*WIKI_FILES, "on_issue")
    }
    assert {name for name in WIKI_FILES if codes[name] == 200} == expected(reader, state), codes
    assert {codes[name] for name in WIKI_FILES} <= {200, 404}, codes
    assert codes["on_issue"] == 200, codes


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("reader", READERS)
async def test_web_download_follows_the_page_and_the_wiki(
    client: AsyncClient, db_session: AsyncSession, files: WikiFiles, reader: str, state: str
) -> None:
    """The same route as the web pages call it: the browser's session cookie, no API key."""
    await switch(db_session, files, state)
    await use_browser(client, files.world.user(reader))
    codes = {name: (await client.get(_download(files, name))).status_code for name in (*WIKI_FILES, "on_issue")}
    assert {name for name in WIKI_FILES if codes[name] == 200} == expected(reader, state), codes
    assert codes["on_issue"] == 200, codes


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("reader", READERS)
async def test_rest_link_graph_follows_the_page_and_the_wiki(
    client: AsyncClient, db_session: AsyncSession, files: WikiFiles, reader: str, state: str
) -> None:
    await switch(db_session, files, state)
    resp = await call(client, files.world, reader, "GET", f"/api/v1/issues/{files.issue_key}/links/")
    assert resp.status_code == 200, resp.text
    body = resp.text
    shown = {name for name, filename in files.names().items() if filename in body}
    assert shown == expected(reader, state), body
    assert files.leaves.on_issue.filename in body, body


async def test_an_issue_file_is_hidden_from_an_administrator_with_issue_tracking_off(
    client: AsyncClient, db_session: AsyncSession, files: WikiFiles
) -> None:
    """The issue rule binds administrators on the download too, as on every other issue read."""
    from sqlalchemy import delete

    from specivo.models.project import EnabledModule
    from specivo.services.permission_service import clear_role_cache

    url = _download(files, "on_issue")
    assert (await call(client, files.world, "admin", "GET", url)).status_code == 200
    project_id = files.world.project.id
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == project_id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await call(client, files.world, "admin", "GET", url)).status_code == 404
    # The wiki's files do not hang on issue tracking.
    assert (await call(client, files.world, "admin", "GET", _download(files, "on_page"))).status_code == 200


async def test_a_trashed_page_s_files_leave_the_filename_map(db_session: AsyncSession, files: WikiFiles) -> None:
    """Bare filenames in wiki text resolve only to files the reader may download."""
    service, admin = AttachmentService(), files.world.user("admin")
    project = files.world.project
    assert files.leaves.on_page.filename in await service.build_project_attachment_map(db_session, project, admin)
    await switch(db_session, files, "trashed")
    assert files.leaves.on_page.filename not in await service.build_project_attachment_map(db_session, project, admin)


async def _admin_search_admits(db: AsyncSession, files: WikiFiles) -> set[str]:
    """Which of the comments' files the attachment search clause admits for an administrator."""
    from sqlalchemy import text

    from specivo.services.search_service import SearchService

    service, admin = SearchService(), files.world.user("admin")
    clause = service._attachment_visibility_cte_clause(admin)
    params = await service._visibility_params(db, admin)
    ids = {files.file_id(name): name for name in ("on_comment", "on_wiki_comment")}
    rows = await db.execute(
        text(
            "SELECT att.id FROM attachments att"
            " LEFT JOIN issues ai ON att.container_type = 'Issue' AND ai.id = att.container_id"
            " LEFT JOIN wiki_pages awp ON att.container_type = 'WikiPage' AND awp.id = att.container_id"
            " LEFT JOIN wikis aw ON aw.id = awp.wiki_id"
            f" WHERE att.id = ANY(:wanted) {clause}"
        ),
        {**params, "wanted": list(ids)},
    )
    return {ids[att_id] for att_id in rows.scalars()}


@pytest.mark.parametrize("state", [*STATES, "issues_off"])
async def test_attachment_search_admits_an_administrator_s_comment_files_under_the_same_rule(
    db_session: AsyncSession, files: WikiFiles, state: str
) -> None:
    """Search once admitted every comment's file for an administrator, whatever the switches and the trash said."""
    from sqlalchemy import delete

    from specivo.models.project import EnabledModule
    from specivo.services.permission_service import clear_role_cache

    if state == "issues_off":
        project_id = files.world.project.id
        await db_session.execute(
            delete(EnabledModule).where(EnabledModule.project_id == project_id, EnabledModule.name == "issue_tracking")
        )
        await db_session.commit()
        clear_role_cache(db_session)
    else:
        await switch(db_session, files, state)
    wiki = {"on_wiki_comment"} if state in ("on", "issues_off") else set()
    issue = set() if state == "issues_off" else {"on_comment"}
    assert await _admin_search_admits(db_session, files) == wiki | issue
