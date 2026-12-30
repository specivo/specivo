"""The screens of GitHub issue mirroring: the forge link on the issue page and the Repositories tab panel.

The link itself comes from ``mirror_link_for_issue``; these tests replace it, so they pin only what the
page does with a ``MirrorLink``: the row, its links, the deleted state and the "Imported from" line.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.issue_source_ref import IssueSourceRef
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.services.issue_mirror.links import MirrorLink
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory


@dataclass
class World:
    project: Project
    admin: User
    token: str
    issue: Issue


@pytest_asyncio.fixture
async def world(admin_client: AsyncClient, db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="IMP New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="IMP Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name="IMP Normal", position=1)
    db.add_all([tracker, priority])
    await db.flush()
    project = ProjectFactory.build(key="IMP", identifier="issue-mirror-pages", issue_sequence=1)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    admin = admin_client.state.user
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=admin.id,
        subject="Crash on start",
    )
    db.add(issue)
    await db.commit()
    return World(project, admin, admin_client.state.token, issue)


def _link(state: str = "linked", **over: object) -> MirrorLink:
    values: dict[str, object] = {
        "provider": "github",
        "host": "github.com",
        "repo_full_name": "acme/rocket",
        "number": 8,
        "url": "https://github.com/acme/rocket/issues/8",
        "reporter_login": "octo-reader",
        "reporter_url": "https://github.com/octo-reader",
        "state": state,
    }
    values.update(over)
    return MirrorLink(**values)  # type: ignore[arg-type]


def _serve(monkeypatch: pytest.MonkeyPatch, link: MirrorLink | None) -> None:
    async def fake(_session: AsyncSession, _issue: Issue) -> MirrorLink | None:
        return link

    monkeypatch.setattr("specivo.web.pages.issues.mirror_link_for_issue", fake)


async def _issue_page(client: AsyncClient, world: World) -> str:
    resp = await client.get(f"/issue/{world.issue.display_key}/", cookies={"access_token": world.token})
    assert resp.status_code == 200, resp.text[:500]
    return resp.text


def _section(html: str) -> str:
    match = re.search(r'<section class="sp-mirror-link".*?</section>', html, re.S)
    assert match, "no mirror row on the page"
    return match.group(0)


# ---------------------------------------------------------------------------
# Issue page
# ---------------------------------------------------------------------------


async def test_a_mirrored_issue_shows_its_github_issue(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _link())
    row = _section(await _issue_page(admin_client, world))
    assert 'data-state="linked"' in row
    assert 'data-forge-icon="github"' in row
    assert 'href="https://github.com/acme/rocket/issues/8"' in row
    assert ">acme/rocket#8<" in row
    assert 'href="https://github.com/octo-reader"' in row
    assert "octo-reader" in row
    assert 'class="sp-badge-forge"' in row


async def test_every_link_of_the_row_opens_a_new_tab_without_an_opener(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _link())
    anchors = re.findall(r"<a [^>]*>", _section(await _issue_page(admin_client, world)))
    assert len(anchors) == 2
    for anchor in anchors:
        assert 'target="_blank"' in anchor
        assert 'rel="noopener noreferrer"' in anchor


async def test_the_row_names_the_fields_that_differ_as_the_page_does(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _link(differs=("description", "version")))
    row = " ".join(_section(await _issue_page(admin_client, world)).split())
    assert "Different on GitHub:</strong> Description, Version </p>" in row
    for link in (_link(), _link("deleted_on_forge", differs=("description",))):
        _serve(monkeypatch, link)
        assert "issue-mirror-differs" not in _section(await _issue_page(admin_client, world))


@pytest.mark.parametrize(
    ("state", "note", "links"),
    [
        ("transferred", "Transferred on GitHub to a repository not connected here.", 2),
        ("deleted_on_forge", "Deleted on GitHub. This issue stays.", 1),
    ],
)
async def test_a_transferred_or_deleted_github_issue_says_so(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch, state: str, note: str, links: int
) -> None:
    _serve(monkeypatch, _link(state=state))
    row = _section(await _issue_page(admin_client, world))
    assert note in row
    assert len(re.findall(r"<a ", row)) == links


async def test_a_link_whose_issue_was_deleted_shows_the_number_without_links(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _link(state="issue_deleted"))
    row = _section(await _issue_page(admin_client, world))
    assert 'data-state="issue_deleted"' in row
    assert "<a " not in row
    assert "acme/rocket#8" in row
    assert 'data-testid="issue-mirror-link-note"' in row


async def test_a_reporter_without_a_login_leaves_out_the_reporter_line(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _link(reporter_login=None, reporter_url=None))
    row = _section(await _issue_page(admin_client, world))
    assert "issue-mirror-reporter" not in row


async def test_another_forge_gets_the_generic_icon_and_its_own_name(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(
        monkeypatch,
        _link(provider="forgejo", host="code.example.org", url="https://code.example.org/acme/rocket/issues/8"),
    )
    row = _section(await _issue_page(admin_client, world))
    assert 'data-forge-icon="generic"' in row
    assert "On Forgejo" in row


async def test_an_issue_that_mirrors_nothing_has_no_row(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, None)
    assert "issue-mirror-link" not in await _issue_page(admin_client, world)


async def test_the_unpatched_helper_finds_no_link(admin_client: AsyncClient, world: World) -> None:
    assert "issue-mirror-link" not in await _issue_page(admin_client, world)


async def test_the_row_replaces_the_imported_from_line_of_its_own_source(
    admin_client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(
        IssueSourceRef(
            issue_id=world.issue.id, source_system="github", ref="acme/rocket#8", label="acme/rocket#8", is_primary=True
        )
    )
    await db_session.commit()
    _serve(monkeypatch, _link())
    html = await _issue_page(admin_client, world)
    assert "issue-imported-from" not in html
    _serve(monkeypatch, None)
    assert "Imported from: acme/rocket#8" in await _issue_page(admin_client, world)


async def test_an_import_of_another_issue_on_the_same_forge_still_shows(
    admin_client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(
        IssueSourceRef(
            issue_id=world.issue.id, source_system="github", ref="acme/legacy#3", label="acme/legacy#3", is_primary=True
        )
    )
    await db_session.commit()
    _serve(monkeypatch, _link())
    html = await _issue_page(admin_client, world)
    assert "Imported from: acme/legacy#3" in html
    assert "issue-mirror-link" in html


async def test_an_import_from_elsewhere_still_shows_beside_the_row(
    admin_client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(
        IssueSourceRef(issue_id=world.issue.id, source_system="rt", ref="123", label="RT #123", is_primary=True)
    )
    await db_session.commit()
    _serve(monkeypatch, _link())
    html = await _issue_page(admin_client, world)
    assert "Imported from: RT #123" in html
    assert "issue-mirror-link" in html


async def test_the_row_escapes_what_it_shows(
    admin_client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _link(repo_full_name='a/"><script>x()</script>', reporter_login="<b>x</b>"))
    html = await _issue_page(admin_client, world)
    assert "<script>x()</script>" not in html
    assert "<b>x</b>" not in html


# ---------------------------------------------------------------------------
# Repositories tab
# ---------------------------------------------------------------------------


async def test_the_settings_page_carries_the_panel_and_its_data(admin_client: AsyncClient, world: World) -> None:
    resp = await admin_client.get(f"/projects/{world.project.key}/settings/", cookies={"access_token": world.token})
    assert resp.status_code == 200, resp.text[:500]
    html = resp.text
    assert 'x-data="projectIssueMirror"' in html
    assert 'data-testid="issue-mirror-private"' in html
    match = re.search(r'<script type="application/json" id="sp-issue-mirror-data">(.*?)</script>', html, re.S)
    assert match
    data = json.loads(match.group(1))
    assert {t["name"] for t in data["trackers"]} >= {"IMP Bug"}
    assert data["me"]["id"] == world.admin.id
    assert data["projectPublic"] is world.project.is_public
    assert data["i18n"]["errTracker"]
