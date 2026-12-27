"""Where a copied comment shows, that it is marked as an outsider's, and that a deleted one shows nowhere."""

from __future__ import annotations

import pytest
from sqlalchemy import select, text

from specivo.core.config import get_settings
from specivo.mcp.mirror_lines import OUTSIDE_MARK
from specivo.models.journal import Journal
from specivo.models.repository import RepositoryDelivery
from specivo.services.search_index_service import sync_sources
from tests.fixtures.forge_hooks import comment_payload, issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import connect, deliver, mirrored_issues

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

WORD = "gearboxsqueak"


async def _places(client, db, mirror, issue) -> dict[str, str]:
    """Everything a reader gets: the page's feed, REST (issue, comment, search), MCP (comments, history, search)."""
    from specivo.mcp.tools.comments import _list_comments
    from specivo.mcp.tools.search import _search

    journal = await db.scalar(select(Journal).where(Journal.source == "forge"))
    await sync_sources(db, [("journal", journal.id)])
    await db.commit()
    key, headers = issue.display_key, mirror.headers
    cookies = {"access_token": headers["Authorization"].split(" ", 1)[1]}
    urls = {
        "page": f"/issue/{key}/",
        "feed": f"/partials/issues/{key}/activity/",
        "issue": f"/api/v1/issues/{key}/?include=journals",
        "comment": f"/api/v1/issues/{key}/journals/{journal.id}/",
        "search": f"/api/v1/search/?q={WORD}",
    }
    found = {}
    for name, url in urls.items():
        web = name in ("page", "feed")
        resp = await client.get(url, **({"cookies": cookies} if web else {"headers": headers}))
        assert resp.status_code == 200, (name, resp.text[:300])
        # A search answer repeats the words that were asked for.
        found[name] = resp.text.replace(f'"query":"{WORD}"', "")
    client.cookies.clear()
    found["mcp comments"] = await _list_comments(db, mirror.manager, key)
    found["mcp history"] = await _list_comments(db, mirror.manager, key, include_changes=True)
    found["mcp search"] = (await _search(db, mirror.manager, WORD)).replace(f"'{WORD}'", "").replace(f'"{WORD}"', "")
    return found


async def test_a_copied_comment_is_shown_marked_and_a_deleted_one_nowhere(
    client, db_session, mirror, queued, monkeypatch
):
    # Comments by service accounts are left out of the index by default.
    monkeypatch.setattr(get_settings(), "search_exclude_bot_comments", False)
    integration = await connect(client, db_session, mirror)
    await deliver(client, db_session, mirror, integration, issues_payload(), queued)
    (issue,) = await mirrored_issues(db_session, mirror.project)
    words = f"The {WORD} is back"
    await deliver(client, db_session, mirror, integration, comment_payload(text=words), queued)

    shown = await _places(client, db_session, mirror, issue)
    for name in ("feed", "issue", "comment", "search", "mcp comments", "mcp history", "mcp search"):
        assert WORD in shown[name], name
    assert 'data-testid="comment-from-forge"' in shown["feed"]
    assert 'data-testid="comment-composer-hint"' in shown["page"]
    assert "Nobody on GitHub sees it." in shown["page"]
    assert '"source":"forge"' in shown["comment"]
    for name, start in (("mcp comments", "[#"), ("mcp search", "[comment]")):
        (line,) = [line for line in shown[name].splitlines() if line.strip().startswith(start)]
        assert line.endswith(OUTSIDE_MARK), name

    gone = comment_payload(action="deleted", text=words, changed_at="2026-12-20T10:05:00Z")
    await deliver(client, db_session, mirror, integration, gone, queued)
    for name, answer in (await _places(client, db_session, mirror, issue)).items():
        assert WORD not in answer, name
        assert "robin-example" not in answer, name
    # Nor does it stay in the index, the history or the delivery log.
    for table, column in (("search_chunks", "content"), ("journals", "notes"), ("journal_details", "old_value")):
        stmt = text(f"SELECT count(*) FROM {table} WHERE {column} ILIKE :word")
        assert await db_session.scalar(stmt, {"word": f"%{WORD}%"}) == 0, table
    assert [row for row in await db_session.scalars(select(RepositoryDelivery.payload)) if row is not None] == []
