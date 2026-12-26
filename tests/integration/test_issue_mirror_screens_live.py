"""The issue mirror screens on real data: a signed ``issues`` delivery, then the pages that show it.

``test_issue_mirror_pages.py`` pins the templates against a replaced link helper; this file checks
that the real helper, page data and status reach them.
"""

from __future__ import annotations

import json
import re

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue_mirror import MirroredIssue
from tests.fixtures.forge_hooks import REPO, issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import connect, deliver, mirrored_issues

# The shared fixtures.
mirror = support.mirror
queued = support.queued


def _cookies(world: support.Mirror) -> dict[str, str]:
    return {"access_token": world.headers["Authorization"].split(" ", 1)[1]}


async def test_the_issue_page_links_the_github_issue_it_came_from(
    client: AsyncClient, db_session: AsyncSession, mirror: support.Mirror, queued: list[int]
) -> None:
    integration = await connect(client, db_session, mirror)
    await deliver(client, db_session, mirror, integration, issues_payload(number=8), queued)
    (issue,) = await mirrored_issues(db_session, mirror.project)
    link = (await db_session.execute(select(MirroredIssue))).scalar_one()

    resp = await client.get(f"/issue/{issue.display_key}/", cookies=_cookies(mirror))
    assert resp.status_code == 200, resp.text[:500]
    row = re.search(r'<section class="sp-mirror-link".*?</section>', resp.text, re.S)
    assert row, "no mirror row"
    html = row.group(0)
    assert 'data-state="linked"' in html
    assert f">{REPO}#8<" in html
    assert f'href="https://{link.host}/{REPO}/issues/8"' in html
    assert f'href="https://{link.host}/casey-example"' in html
    # The issue's own github source ref is not repeated as "Imported from".
    assert "issue-imported-from" not in resp.text


async def test_the_repositories_tab_carries_providers_people_and_status(
    client: AsyncClient, db_session: AsyncSession, mirror: support.Mirror, queued: list[int]
) -> None:
    integration = await connect(client, db_session, mirror)
    await deliver(client, db_session, mirror, integration, issues_payload(number=9), queued)
    (issue,) = await mirrored_issues(db_session, mirror.project)

    resp = await client.get(f"/projects/{mirror.project.key}/settings/", cookies=_cookies(mirror))
    assert resp.status_code == 200, resp.text[:500]
    html = resp.text
    assert 'mirrorProviders: ["github"]' in html
    data = json.loads(re.search(r'id="sp-issue-mirror-data">(.*?)</script>', html, re.S).group(1))
    assert data["people"][str(mirror.alice.id)]["login"] == "ghm_alice"
    assert data["me"]["id"] == mirror.manager.id
    # The row's status names the issue just created.
    assert f'"key": "{issue.display_key}"' in html
