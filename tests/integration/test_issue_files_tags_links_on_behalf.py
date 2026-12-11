"""Files, tags and development links of an issue, written by an agent acting for a person.

World: ``on_behalf_writes_world``. Each write is refused with 403
``on_behalf_of_not_permitted`` (audited, nothing stored, no file left on
disk) when the person the agent works for could not make it (404 when the
person cannot even see the issue: it is hidden from the agent too), by the rule
the agent itself is held to: a file needs the right to add files to its
issue or comment, changing somebody else's file the right to manage them
(the person's and the agent's own files count as the person's own); tags
and development links need ``edit_issues`` and the issue in sight. An agent
for a member and an autonomous agent work as before; people signed in are
not affected.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.repository import IssueCommitLink, RepositoryCommit
from specivo.models.tag import Tag, TagLink
from specivo.schemas.issue import IssueCreate
from specivo.services import attachment_service
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from tests.fixtures.forge_hooks import make_integration
from tests.integration.on_behalf_rest import (
    OUT_OF_REACH,
    denied_by_own_rules,
    hidden,
    refused,
    refused_for,
    send,
    stopped,
)
from tests.integration.on_behalf_writes_world import (
    World,
    build_world,
    comment_count,
    grant,
    new_issue,
    refusals,
    stored_issue,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Agents whose person may not make the write: no access to ``home``, a reader, cannot see ``seed``.
BARRED = ("for_priya", "for_dana", "for_omar")
#: Agents that keep working: one for a member, one for nobody.
ALLOWED = ("for_alex", "loner")
PDF = b"%PDF-1.4\n% on behalf\n"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBF")


@pytest.fixture(autouse=True)
def upload_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Store uploads in a per-test directory, so a stray file shows."""
    monkeypatch.setattr(attachment_service, "_upload_dir", tmp_path)
    return tmp_path


def _stored_files(upload_dir: Path) -> list[str]:
    return sorted(p.name for p in upload_dir.iterdir() if p.is_file())


async def _file(
    db: AsyncSession,
    w: World,
    upload_dir: Path,
    who: str,
    container: str,
    container_id: int,
    *,
    for_person: str | None = None,
) -> int:
    """A file by *who* on a container, written directly (no principal), uploaded for *for_person*: its id."""
    disk = f"{who}-{container}-{container_id}.pdf"
    (upload_dir / disk).write_bytes(PDF)
    attachment = Attachment(
        container_type=container,
        container_id=container_id,
        filename=f"{who}.pdf",
        disk_filename=disk,
        content_type="application/pdf",
        filesize=len(PDF),
        author_id=w.user(who).id,
        on_behalf_of_id=w.user(for_person).id if for_person else None,
        content_hash=hashlib.sha256(PDF).hexdigest(),
    )
    db.add(attachment)
    await db.commit()
    return attachment.id


async def _attachment_ids(db: AsyncSession, container: str, container_id: int) -> list[int]:
    stmt = select(Attachment.id).where(Attachment.container_type == container, Attachment.container_id == container_id)
    return sorted(await db.scalars(stmt))


async def _upload(client: AsyncClient, w: World, who: str, container: str, container_id: int) -> Response:
    return await send(
        client,
        w,
        who,
        "POST",
        "/attachments/",
        data={"container_type": container, "container_id": str(container_id)},
        files={"file": ("report.pdf", PDF, "application/pdf")},
    )


async def _omars_issue(db: AsyncSession, w: World) -> Issue:
    """An issue of ``home`` by ``omar``, the only kind he sees."""
    data = IssueCreate(project_key=w.home.key, tracker_id=w.tracker.id, subject="Omar's")
    issue = await IssueService().create(db, w.home, data, w.user("omar"))
    await db.commit()
    return issue


# ---------------------------------------------------------------------------
# Issue files: upload, delete, describe
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_uploading_to_an_issue_is_refused_and_leaves_no_file(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, who: str
) -> None:
    w = world
    refused_now = stopped(await _upload(client, w, who, "Issue", w.seed_id), who, w.seed_key, "Seed")
    assert await _attachment_ids(db_session, "Issue", w.seed_id) == []
    assert _stored_files(upload_dir) == []
    if refused_now:
        rows = await refusals(db_session, w.user(who))
        assert rows and rows[0].project_id == w.home.id


@pytest.mark.parametrize("who", ALLOWED)
async def test_uploading_to_an_issue_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, who: str
) -> None:
    w = world
    resp = await _upload(client, w, who, "Issue", w.seed_id)
    assert resp.status_code == 201, resp.text
    assert await _attachment_ids(db_session, "Issue", w.seed_id) == [resp.json()["id"]]
    assert len(_stored_files(upload_dir)) == 1


@pytest.mark.parametrize("who", BARRED)
async def test_deleting_or_describing_an_issue_file_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, who: str
) -> None:
    w = world
    file_id = await _file(db_session, w, upload_dir, "alex", "Issue", w.seed_id)
    stopped(await send(client, w, who, "DELETE", f"/attachments/{file_id}/"), who, w.seed_key)
    stopped(await send(client, w, who, "PATCH", f"/attachments/{file_id}/", json={"description": "By agent"}), who)
    attachment = await db_session.get(Attachment, file_id, populate_existing=True)
    assert attachment is not None and attachment.description is None
    assert _stored_files(upload_dir) == [attachment.disk_filename]


@pytest.mark.parametrize("who", ALLOWED)
async def test_deleting_an_issue_file_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, who: str
) -> None:
    w = world
    file_id = await _file(db_session, w, upload_dir, "alex", "Issue", w.seed_id)
    resp = await send(client, w, who, "PATCH", f"/attachments/{file_id}/", json={"description": "Checked"})
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, who, "DELETE", f"/attachments/{file_id}/")
    assert resp.status_code == 204, resp.text
    assert await _attachment_ids(db_session, "Issue", w.seed_id) == []


async def test_the_agents_own_file_counts_as_the_persons_own(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    """``dana`` may comment (so add files) but not edit issues: her agent changes its own file, not alex's."""
    w = world
    await grant(db_session, w, "dana", "home", ["add_issue_notes"])
    own = await _file(db_session, w, upload_dir, "for_dana", "Issue", w.seed_id, for_person="dana")
    others = await _file(db_session, w, upload_dir, "alex", "Issue", w.seed_id)
    refused(await send(client, w, "for_dana", "DELETE", f"/attachments/{others}/"))
    resp = await send(client, w, "for_dana", "DELETE", f"/attachments/{own}/")
    assert resp.status_code == 204, resp.text
    assert await _attachment_ids(db_session, "Issue", w.seed_id) == [others]


@pytest.mark.parametrize("for_person", ["alex", None])
async def test_a_file_the_agent_uploaded_for_somebody_else_is_not_the_persons_own(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, for_person: str | None
) -> None:
    """After a move to ``dana``, the file her agent uploaded for ``alex`` (or for nobody) is not hers to change."""
    w = world
    await grant(db_session, w, "dana", "home", ["add_issue_notes"])
    earlier = await _file(db_session, w, upload_dir, "for_dana", "Issue", w.seed_id, for_person=for_person)
    refused(await send(client, w, "for_dana", "DELETE", f"/attachments/{earlier}/"))
    refused(await send(client, w, "for_dana", "PATCH", f"/attachments/{earlier}/", json={"description": "Mine"}))
    assert await _attachment_ids(db_session, "Issue", w.seed_id) == [earlier]


async def test_an_upload_records_the_person_the_agent_worked_for(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    w = world
    by_agent = await _upload(client, w, "for_alex", "Issue", w.seed_id)
    by_loner = await _upload(client, w, "loner", "Issue", w.seed_id)
    by_person = await _upload(client, w, "alex", "Issue", w.seed_id)
    stored = {
        resp.json()["id"]: (await db_session.get(Attachment, resp.json()["id"], populate_existing=True))
        for resp in (by_agent, by_loner, by_person)
    }
    assert [stored[r.json()["id"]].on_behalf_of_id for r in (by_agent, by_loner, by_person)] == [
        w.user("alex").id,
        None,
        None,
    ]


async def test_people_keep_their_own_file_rules(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    w = world
    denied_by_own_rules(await _upload(client, w, "dana", "Issue", w.seed_id))
    resp = await _upload(client, w, "alex", "Issue", w.seed_id)
    assert resp.status_code == 201, resp.text
    denied_by_own_rules(await send(client, w, "dana", "DELETE", f"/attachments/{resp.json()['id']}/"))
    resp = await send(client, w, "alex", "DELETE", f"/attachments/{resp.json()['id']}/")
    assert resp.status_code == 204, resp.text


@pytest.mark.parametrize(("who", "allowed"), [("for_priya", False), ("for_dana", False), *[(a, True) for a in ALLOWED]])
async def test_a_wiki_pages_files_take_the_persons_right_to_edit_the_page(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, who: str, allowed: bool
) -> None:
    w = world
    resp = await _upload(client, w, who, "WikiPage", w.page_id)
    if not allowed:
        # Priya cannot reach ``home``: its wiki is hidden from her agent.
        if who == "for_priya":
            hidden(resp)
        else:
            refused(resp)
        assert await _attachment_ids(db_session, "WikiPage", w.page_id) == []
        assert _stored_files(upload_dir) == []
        return
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, who, "DELETE", f"/attachments/{resp.json()['id']}/")
    assert resp.status_code == 204, resp.text
    assert await _attachment_ids(db_session, "WikiPage", w.page_id) == []


# ---------------------------------------------------------------------------
# Files sent with a comment
# ---------------------------------------------------------------------------


async def test_a_comment_with_files_is_refused_and_leaves_no_file(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    w = world
    before = await comment_count(db_session, w.seed_id)
    resp = await send(
        client,
        w,
        "for_priya",
        "POST",
        f"/issues/{w.seed_key}/journals/with-files/",
        data={"notes": "With a file"},
        files=[("files", ("report.pdf", PDF, "application/pdf"))],
    )
    hidden(resp, w.seed_key)
    assert await comment_count(db_session, w.seed_id) == before
    assert _stored_files(upload_dir) == []


async def _agent_comment(db: AsyncSession, w: World, who: str) -> int:
    seed = await stored_issue(db, w.seed_id)
    assert seed is not None
    journal = await JournalService().add_comment(db, seed, w.user(who), "With files")
    journal.on_behalf_of_id = w.user(who).works_for_id  # as written through the agent's key
    await db.commit()
    return journal.id


async def test_adding_a_file_to_a_comment_is_refused_and_leaves_no_file(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    """``for_dana`` may edit its own comments; ``dana`` may not edit any."""
    w = world
    await grant(db_session, w, "for_dana", "home", ["edit_own_notes"])
    journal_id = await _agent_comment(db_session, w, "for_dana")
    url = f"/issues/{w.seed_key}/journals/{journal_id}/"
    files = [("files", ("report.pdf", PDF, "application/pdf"))]
    refused(await send(client, w, "for_dana", "PATCH", url, data={"notes": "More"}, files=files))
    refused(await _upload(client, w, "for_dana", "Journal", journal_id))
    assert await _attachment_ids(db_session, "Journal", journal_id) == []
    assert _stored_files(upload_dir) == []
    journal = await db_session.get(Journal, journal_id, populate_existing=True)
    assert journal is not None and journal.notes == "With files"


async def test_removing_somebody_elses_file_from_a_comment_needs_edit_notes_for_the_person(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    """The agent may (``edit_notes``); ``alex`` edits only his own and his agent's comments and files."""
    w = world
    await grant(db_session, w, "for_alex", "home", ["edit_notes"])
    await grant(db_session, w, "alex", "home", ["edit_own_notes"])
    journal_id = await _agent_comment(db_session, w, "for_alex")
    own = await _file(db_session, w, upload_dir, "for_alex", "Journal", journal_id, for_person="alex")
    others = await _file(db_session, w, upload_dir, "loner", "Journal", journal_id)
    url = f"/issues/{w.seed_key}/journals/{journal_id}/"
    refused(await send(client, w, "for_alex", "PATCH", url, data={"remove_attachment_ids": str(others)}))
    refused(await send(client, w, "for_alex", "DELETE", f"/attachments/{others}/"))
    assert await _attachment_ids(db_session, "Journal", journal_id) == sorted([own, others])
    resp = await send(client, w, "for_alex", "PATCH", url, data={"remove_attachment_ids": str(own)})
    assert resp.status_code == 200, resp.text
    assert await _attachment_ids(db_session, "Journal", journal_id) == [others]


async def test_uploading_to_a_comment_follows_whose_comment_it_is(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    """``alex`` edits own comments only: his agent adds files to its comment written for him, not to loner's."""
    w = world
    await grant(db_session, w, "for_alex", "home", ["edit_notes"])
    await grant(db_session, w, "alex", "home", ["edit_own_notes"])
    own = await _agent_comment(db_session, w, "for_alex")
    others = await _agent_comment(db_session, w, "loner")
    refused(await _upload(client, w, "for_alex", "Journal", others))
    resp = await _upload(client, w, "for_alex", "Journal", own)
    assert resp.status_code == 201, resp.text
    assert await _attachment_ids(db_session, "Journal", others) == []
    assert await _attachment_ids(db_session, "Journal", own) == [resp.json()["id"]]
    assert len(_stored_files(upload_dir)) == 1


# ---------------------------------------------------------------------------
# Tags (REST; the MCP tool in test_mcp_issue_tags_on_behalf)
# ---------------------------------------------------------------------------


async def _tag_names(db: AsyncSession, issue_id: int) -> list[str]:
    stmt = select(Tag.name).join(TagLink, TagLink.tag_id == Tag.id).where(TagLink.issue_id == issue_id)
    return sorted(await db.scalars(stmt))


async def _tagged(db: AsyncSession, w: World, name: str) -> int:
    """``seed`` carries tag *name* (added directly): the tag's id."""
    from specivo.services.tag_service import TagService

    tag, _created = await TagService().add_to_issue(db, w.home, w.seed_id, name, w.user("alex"))
    await db.commit()
    return tag.id


@pytest.mark.parametrize("who", BARRED)
async def test_tagging_an_issue_is_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    tag_id = await _tagged(db_session, w, "kept")
    tags_url = f"/issues/{w.seed_key}/tags/"
    refused_now = stopped(await send(client, w, who, "POST", tags_url, json={"name": "new"}), who, w.seed_key)
    stopped(await send(client, w, who, "PUT", tags_url, json={"names": ["other"]}), who)
    stopped(await send(client, w, who, "DELETE", f"{tags_url}{tag_id}/"), who)
    bulk = {"issue_ids": [w.seed_id], "add": ["bulk"], "remove": [tag_id]}
    # The project's bulk route asks the guard before it reads any issue: refused when the person may not
    # edit issues there; ``omar`` may, but sees no ``seed``, so nothing is tagged.
    bulk_resp = await send(client, w, who, "POST", f"/projects/{w.home.key}/issues/bulk-tags/", json=bulk)
    if who == "for_omar":
        assert bulk_resp.status_code == 200 and bulk_resp.json()["issues"] == 0, bulk_resp.text
    else:
        refused_for(who, bulk_resp)  # ``priya`` cannot reach ``home``: hidden from her agent, audited
    assert await _tag_names(db_session, w.seed_id) == ["kept"]
    assert await db_session.scalar(select(func.count(Tag.id)).where(Tag.project_id == w.home.id)) == 1
    if refused_now:
        rows = await refusals(db_session, w.user(who))
        assert rows and rows[0].permission == "edit_issues"
    if who in OUT_OF_REACH:
        rows = await refusals(db_session, w.user(who))
        assert {(r.project_id, r.permission) for r in rows} == {(w.home.id, None)}


@pytest.mark.parametrize("who", ALLOWED)
async def test_tagging_an_issue_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    tag_id = await _tagged(db_session, w, "kept")
    tags_url = f"/issues/{w.seed_key}/tags/"
    assert (await send(client, w, who, "POST", tags_url, json={"name": "new"})).status_code == 201
    assert (await send(client, w, who, "DELETE", f"{tags_url}{tag_id}/")).status_code == 204
    assert await _tag_names(db_session, w.seed_id) == ["new"]
    assert (await send(client, w, who, "PUT", tags_url, json={"names": ["set"]})).status_code == 200
    bulk = {"issue_ids": [w.seed_id], "add": ["bulk"]}
    resp = await send(client, w, who, "POST", f"/projects/{w.home.key}/issues/bulk-tags/", json=bulk)
    assert resp.status_code == 200, resp.text
    assert await _tag_names(db_session, w.seed_id) == ["bulk", "set"]


async def test_bulk_tagging_an_issue_the_person_cannot_see_is_hidden(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``omar`` sees his own issue only: a hidden issue in the batch is left out like a missing one."""
    w = world
    own = await _omars_issue(db_session, w)
    bulk = {"issue_ids": [own.id, w.seed_id], "add": ["bulk"]}
    resp = await send(client, w, "for_omar", "POST", f"/projects/{w.home.key}/issues/bulk-tags/", json=bulk)
    assert resp.status_code == 200, resp.text
    assert resp.json()["issues"] == 1
    assert await _tag_names(db_session, own.id) == ["bulk"]
    assert await _tag_names(db_session, w.seed_id) == []


async def test_people_keep_their_own_tag_rules(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    tags_url = f"/issues/{w.seed_key}/tags/"
    denied_by_own_rules(await send(client, w, "dana", "POST", tags_url, json={"name": "dana"}))
    assert (await send(client, w, "alex", "POST", tags_url, json={"name": "alex"})).status_code == 201
    assert await _tag_names(db_session, w.seed_id) == ["alex"]


# ---------------------------------------------------------------------------
# Development links: detach and move
# ---------------------------------------------------------------------------


async def _linked_commit(db: AsyncSession, w: World) -> int:
    """A commit of a ``home`` repository linked to ``seed``: its id."""
    integration = await make_integration(db, w.home, repo=f"acme/{w.home.key.lower()}")
    commit = RepositoryCommit(integration_id=integration.id, sha="a" * 40, message=f"{w.seed_key} work")
    db.add(commit)
    await db.flush()
    db.add(IssueCommitLink(commit_id=commit.id, issue_id=w.seed_id, source="manual"))
    await db.commit()
    return commit.id


async def _links(db: AsyncSession, commit_id: int) -> list[int]:
    return sorted(await db.scalars(select(IssueCommitLink.issue_id).where(IssueCommitLink.commit_id == commit_id)))


@pytest.mark.parametrize("who", BARRED)
async def test_detaching_or_moving_a_commit_is_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    commit_id = await _linked_commit(db_session, w)
    _target_id, target_key = await new_issue(db_session, w, "home", "Target")
    url = f"/issues/{w.seed_key}/development/commits/{commit_id}/"
    stopped(await send(client, w, who, "DELETE", url), who, w.seed_key)
    stopped(await send(client, w, who, "POST", f"{url}move/", json={"target_issue_ref": target_key}), who)
    assert await _links(db_session, commit_id) == [w.seed_id]


async def test_moving_a_commit_to_an_issue_the_person_cannot_see_is_hidden(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``omar`` sees his own issue, not ``seed``: his agent may not move a commit onto it."""
    w = world
    commit_id = await _linked_commit(db_session, w)
    own = await _omars_issue(db_session, w)
    link = await db_session.scalar(select(IssueCommitLink).where(IssueCommitLink.commit_id == commit_id))
    assert link is not None
    link.issue_id = own.id
    await db_session.commit()
    url = f"/issues/{own.display_key}/development/commits/{commit_id}/move/"
    hidden(await send(client, w, "for_omar", "POST", url, json={"target_issue_ref": w.seed_key}), w.seed_key)
    assert await _links(db_session, commit_id) == [own.id]


@pytest.mark.parametrize("who", ALLOWED)
async def test_detaching_and_moving_a_commit_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    commit_id = await _linked_commit(db_session, w)
    target_id, target_key = await new_issue(db_session, w, "home", "Target")
    url = f"/issues/{w.seed_key}/development/commits/{commit_id}/"
    resp = await send(client, w, who, "POST", f"{url}move/", json={"target_issue_ref": target_key})
    assert resp.status_code == 204, resp.text
    assert await _links(db_session, commit_id) == [target_id]
    resp = await send(client, w, who, "DELETE", f"/issues/{target_key}/development/commits/{commit_id}/")
    assert resp.status_code == 204, resp.text
    assert await _links(db_session, commit_id) == []


async def test_people_keep_their_own_development_link_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    commit_id = await _linked_commit(db_session, w)
    url = f"/issues/{w.seed_key}/development/commits/{commit_id}/"
    denied_by_own_rules(await send(client, w, "dana", "DELETE", url))
    assert (await send(client, w, "alex", "DELETE", url)).status_code == 204
    assert await _links(db_session, commit_id) == []
