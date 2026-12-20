"""Files attached to issue comments.

A comment is written with its files in one multipart request
(``POST /issues/{key}/journals/with-files/``) and edited the same way
(``PATCH /issues/{key}/journals/{id}/``): text, files to add, files to remove.
The comment and its files are saved together; a refused file fails the whole
request and leaves no row and no file behind. A comment may be files alone.
Images get a WebP thumbnail; the issue page shows the files as tiles under the
comment, the Attachments tab lists them labelled with their comment, and the
history records each file added to or removed from a comment by name.
Editing takes ``edit_notes``, or ``edit_own_notes`` on one's own comment.
"""

from __future__ import annotations

import io
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import UploadFile
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.journal import ATTACHMENT_DETAIL, Journal, JournalDetail
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services import attachment_service
from specivo.services.attachment_service import AttachmentService
from specivo.services.comment_service import CommentService
from specivo.services.journal_service import JournalService
from specivo.services.notification_email import IssueMail, MailEvent, build_payload
from specivo.services.permission_service import clear_role_cache
from specivo.testing.notification_email import sweep_mail
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

KEY = "CMTF"


@pytest.fixture(autouse=True)
def upload_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Store uploads in a per-test directory."""
    monkeypatch.setattr(attachment_service, "_upload_dir", tmp_path)
    return tmp_path


@pytest_asyncio.fixture
async def issue(db_session: AsyncSession) -> Issue:
    clear_role_cache(db_session)
    project = ProjectFactory.build(key=KEY, identifier=KEY.lower(), name="Comment files", is_public=False)
    db_session.add(project)
    await db_session.flush()
    db_session.add_all([EnabledModule(project_id=project.id, name=m) for m in ("issue_tracking", "wiki")])
    status = StatusFactory.build(name=f"{KEY} New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name=f"{KEY} Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{KEY} Normal", position=1)
    db_session.add_all([tracker, priority])
    await db_session.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        subject="Screenshots of the login page",
    )
    db_session.add(issue)
    await db_session.commit()
    yield issue
    clear_role_cache(db_session)


async def _member(db: AsyncSession, issue: Issue, login: str, permissions: list[str]) -> User:
    user = UserFactory.build(login=login, status="active")
    role = Role(name=f"{KEY} {login}", permissions=permissions, builtin=0, issues_visibility="all")
    db.add_all([user, role])
    await db.flush()
    member = Member(user_id=user.id, project_id=issue.project_id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return user


async def _bearer(client: AsyncClient, user: User) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _png(name: str, size: tuple[int, int] = (800, 600), color: str = "red") -> tuple[str, io.BytesIO, str]:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    buf.seek(0)
    return (name, buf, "image/png")


def _pdf(name: str = "report.pdf") -> tuple[str, io.BytesIO, str]:
    return (name, io.BytesIO(b"%PDF-1.4\n% test\n"), "application/pdf")


async def _post(client: AsyncClient, issue: Issue, notes: str, files: list, headers: dict[str, str] | None = None):
    return await client.post(
        f"/api/v1/issues/{issue.display_key}/journals/with-files/",
        data={"notes": notes},
        files=[("files", f) for f in files],
        headers=headers or {},
    )


async def _patch(client: AsyncClient, issue: Issue, journal_id: int, *, headers=None, notes=None, files=(), remove=()):
    data: dict = {}
    if notes is not None:
        data["notes"] = notes
    if remove:
        data["remove_attachment_ids"] = [str(i) for i in remove]
    return await client.patch(
        f"/api/v1/issues/{issue.display_key}/journals/{journal_id}/",
        data=data,
        files=[("files", f) for f in files] or None,
        headers=headers or {},
    )


def _stored_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


async def _comment_files(db: AsyncSession, journal_id: int) -> list[Attachment]:
    rows = await db.execute(
        select(Attachment)
        .where(Attachment.container_type == "Journal", Attachment.container_id == journal_id)
        .order_by(Attachment.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars().all())


async def _file_changes(db: AsyncSession, issue: Issue) -> list[tuple[int, str | None, str | None]]:
    rows = await db.execute(
        select(Journal.id, JournalDetail.old_value, JournalDetail.new_value)
        .join(JournalDetail, JournalDetail.journal_id == Journal.id)
        .where(Journal.issue_id == issue.id, JournalDetail.property == ATTACHMENT_DETAIL)
        .order_by(JournalDetail.id)
    )
    return [tuple(row) for row in rows.all()]


# ---------------------------------------------------------------------------
# Creating a comment with files
# ---------------------------------------------------------------------------


async def test_a_comment_with_three_images_and_a_pdf(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, upload_dir: Path
) -> None:
    files = [_png("one.png"), _png("two.png", color="blue"), _png("three.png", color="green"), _pdf()]
    resp = await _post(admin_client, issue, "Screens attached.", files)

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["notes"] == "Screens attached."
    names = [a["filename"] for a in body["attachments"]]
    assert names == ["one.png", "two.png", "three.png", "report.pdf"]
    by_name = {a["filename"]: a for a in body["attachments"]}
    assert by_name["one.png"]["thumbnail_url"].endswith(f"/api/v1/attachments/{by_name['one.png']['id']}/thumbnail/")
    assert by_name["report.pdf"]["thumbnail_url"] is None
    assert by_name["report.pdf"]["download_url"].endswith("/download/")

    stored = await _comment_files(db_session, body["id"])
    assert [a.filename for a in stored] == names
    assert all((upload_dir / a.disk_filename).is_file() for a in stored)
    # Recorded in the comment's own history entry, one detail per file.
    assert await _file_changes(db_session, issue) == [(body["id"], None, name) for name in names]


async def test_a_comment_may_be_files_alone(admin_client: AsyncClient, db_session: AsyncSession, issue: Issue) -> None:
    resp = await _post(admin_client, issue, "", [_png("only.png")])

    assert resp.status_code == 201, resp.text
    journal_id = resp.json()["id"]
    journals = JournalService()
    comments, total = await journals.list_comments(db_session, issue.id)
    assert total == 1 and [c.id for c in comments] == [journal_id]
    assert await journals.count_comments(db_session, issue.id) == 1

    page = await admin_client.get(f"/issue/{issue.display_key}/")
    assert page.status_code == 200
    assert 'data-testid="comment-attachment"' in page.text
    assert f'data-testid="comment-{journal_id}"' in page.text


async def test_an_empty_comment_is_refused(admin_client: AsyncClient, issue: Issue) -> None:
    resp = await _post(admin_client, issue, "   ", [])
    assert resp.status_code == 422, resp.text


async def test_a_refused_file_keeps_nothing(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, upload_dir: Path
) -> None:
    files = [_png("fine.png"), ("tool.exe", io.BytesIO(b"MZ"), "application/x-msdownload")]
    resp = await _post(admin_client, issue, "Two files.", files)

    assert resp.status_code == 422, resp.text
    assert "tool.exe" in resp.text
    assert (await db_session.execute(select(Journal).where(Journal.issue_id == issue.id))).first() is None
    assert _stored_files(upload_dir) == []


async def test_commenting_with_files_takes_add_issue_notes(
    client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    reader = await _member(db_session, issue, "cmtf_reader", ["view_issues"])
    commenter = await _member(db_session, issue, "cmtf_commenter", ["view_issues", "add_issue_notes"])

    refused = await _post(client, issue, "Hi", [_pdf()], await _bearer(client, reader))
    assert refused.status_code == 403

    created = await _post(client, issue, "Hi", [_pdf()], await _bearer(client, commenter))
    assert created.status_code == 201, created.text
    assert [a["filename"] for a in created.json()["attachments"]] == ["report.pdf"]


async def test_the_mail_names_the_files(db_session: AsyncSession, issue: Issue) -> None:
    mail = IssueMail(
        kind="comment",
        reason="watching",
        to_email="reader@example.com",
        timezone="UTC",
        issue_id=issue.id,
        issue_key=issue.display_key,
        issue_subject=issue.subject,
        project_id=issue.project_id,
        actor_id=None,
        events=[
            MailEvent(
                actor_name="Dana Reed",
                occurred_at=utcnow(),
                journal_id=1,
                comment_text="",
                attachment_names=["crash.log", "screen.png"],
            )
        ],
    )

    payload = build_payload(mail)

    assert "crash.log" in (payload.body_text or "") and "screen.png" in (payload.body_text or "")
    assert "crash.log" in (payload.body_html or "") and "screen.png" in (payload.body_html or "")
    assert payload.body_plain == "crash.log, screen.png"


async def test_a_comment_with_files_mails_the_watchers_with_the_file_names(
    client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    commenter = await _member(db_session, issue, "cmtf_files_author", ["view_issues", "add_issue_notes"])
    watcher = await _member(db_session, issue, "cmtf_files_watcher", ["view_issues"])
    db_session.add(Watcher(issue_id=issue.id, user_id=watcher.id))
    await db_session.commit()

    with patch("specivo.tasks.notifications.send_notification_email.delay") as delay:
        created = await _post(client, issue, "See the log", [_pdf()], await _bearer(client, commenter))
        assert created.status_code == 201, created.text
        # A comment on a watched issue is mailed by the sweeper once the delay has passed.
        await sweep_mail(db_session, later=timedelta(hours=1))

    [call] = [c for c in delay.call_args_list if c.args[0] == watcher.email]
    assert "report.pdf" in call.args[3]


# ---------------------------------------------------------------------------
# Editing a comment
# ---------------------------------------------------------------------------


async def test_edit_removes_one_image_and_adds_another(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, upload_dir: Path
) -> None:
    created = await _post(admin_client, issue, "Before.", [_png("a.png"), _png("b.png"), _pdf()])
    assert created.status_code == 201, created.text
    journal_id = created.json()["id"]
    removed = next(a for a in created.json()["attachments"] if a["filename"] == "a.png")
    removed_disk = (await db_session.get(Attachment, removed["id"])).disk_filename

    resp = await _patch(admin_client, issue, journal_id, files=[_png("c.png")], remove=[removed["id"]])

    assert resp.status_code == 200, resp.text
    assert [a["filename"] for a in resp.json()["attachments"]] == ["b.png", "report.pdf", "c.png"]
    assert resp.json()["edited_at"] is None  # the text did not change
    assert not (upload_dir / removed_disk).exists()
    changes = await _file_changes(db_session, issue)
    # The edit is one new history entry: the added file and the removed one, by name.
    edit_entry = {jid for jid, _old, _new in changes if jid != journal_id}
    assert len(edit_entry) == 1
    assert [(old, new) for jid, old, new in changes if jid != journal_id] == [(None, "c.png"), ("a.png", None)]

    page = await admin_client.get(f"/issue/{issue.display_key}/")
    text = " ".join(page.text.split())
    assert "File a.png deleted" in text and "File c.png added" in text
    # Files still on the comment are tiles, not change lines.
    assert "File b.png added" not in text


async def test_edit_changes_the_text_and_marks_it_edited(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    created = await _post(admin_client, issue, "First draft.", [])
    journal_id = created.json()["id"]

    resp = await _patch(admin_client, issue, journal_id, notes="Second draft.")

    assert resp.status_code == 200, resp.text
    assert resp.json()["notes"] == "Second draft."
    assert resp.json()["edited_at"] is not None
    assert resp.json()["edited_by_id"] == admin_client.state.user.id
    page = await admin_client.get(f"/issue/{issue.display_key}/")
    assert 'data-testid="comment-edited"' in page.text


async def test_edit_cannot_leave_an_empty_comment(admin_client: AsyncClient, issue: Issue) -> None:
    created = await _post(admin_client, issue, "", [_pdf()])
    file_id = created.json()["attachments"][0]["id"]

    resp = await _patch(admin_client, issue, created.json()["id"], remove=[file_id])
    assert resp.status_code == 422, resp.text


async def test_edit_refuses_a_file_of_another_comment(admin_client: AsyncClient, issue: Issue) -> None:
    first = await _post(admin_client, issue, "One", [_pdf("one.pdf")])
    second = await _post(admin_client, issue, "Two", [_pdf("two.pdf")])
    other_file = second.json()["attachments"][0]["id"]

    resp = await _patch(admin_client, issue, first.json()["id"], remove=[other_file])
    assert resp.status_code == 404, resp.text


async def test_editing_takes_the_note_editing_rights(
    client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    author = await _member(db_session, issue, "cmtf_author", ["view_issues", "add_issue_notes", "edit_own_notes"])
    bystander = await _member(db_session, issue, "cmtf_bystander", ["view_issues", "add_issue_notes"])
    moderator = await _member(db_session, issue, "cmtf_moderator", ["view_issues", "edit_notes"])
    author_h = await _bearer(client, author)
    created = await _post(client, issue, "Mine.", [_pdf()], author_h)
    assert created.status_code == 201, created.text
    journal_id = created.json()["id"]
    file_id = created.json()["attachments"][0]["id"]

    # Without edit_notes, someone else's comment can neither get nor lose files.
    bystander_h = await _bearer(client, bystander)
    assert (await _patch(client, issue, journal_id, headers=bystander_h, files=[_pdf("x.pdf")])).status_code == 403
    assert (await _patch(client, issue, journal_id, headers=bystander_h, remove=[file_id])).status_code == 403
    assert [a.filename for a in await _comment_files(db_session, journal_id)] == ["report.pdf"]

    # The author edits their own comment with edit_own_notes.
    own = await _patch(client, issue, journal_id, headers=author_h, files=[_png("own.png")])
    assert own.status_code == 200, own.text

    # A moderator with edit_notes may remove the author's files.
    moderated = await _patch(client, issue, journal_id, headers=await _bearer(client, moderator), remove=[file_id])
    assert moderated.status_code == 200, moderated.text
    assert [a.filename for a in await _comment_files(db_session, journal_id)] == ["own.png"]

    # The page offers the edit control only to those who may use it.
    page = await client.get(f"/issue/{issue.display_key}/", headers=bystander_h)
    assert 'data-testid="comment-edit-link"' not in page.text
    page = await client.get(f"/issue/{issue.display_key}/", headers=author_h)
    assert 'data-testid="comment-edit-link"' in page.text


async def test_a_field_change_entry_is_not_an_editable_comment(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    entry = Journal(issue_id=issue.id, project_id=issue.project_id, user_id=admin_client.state.user.id, sequence=1)
    db_session.add(entry)
    await db_session.commit()

    resp = await _patch(admin_client, issue, entry.id, notes="Sneaked in.")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Thumbnails, display, Attachments tab
# ---------------------------------------------------------------------------


async def test_thumbnails_are_small_webp_images(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, upload_dir: Path
) -> None:
    created = await _post(admin_client, issue, "Big image.", [_png("wide.png", size=(2000, 1000)), _pdf()])
    by_name = {a["filename"]: a for a in created.json()["attachments"]}

    resp = await admin_client.get(f"/api/v1/attachments/{by_name['wide.png']['id']}/thumbnail/")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(resp.content)) as thumb:
        assert thumb.format == "WEBP"
        assert max(thumb.size) <= 320 and thumb.size == (320, 160)
    assert list((upload_dir / "thumbnails").glob("*.webp"))

    # The second request is served from the cache.
    again = await admin_client.get(f"/api/v1/attachments/{by_name['wide.png']['id']}/thumbnail/")
    assert again.status_code == 200 and again.content == resp.content

    assert (await admin_client.get(f"/api/v1/attachments/{by_name['report.pdf']['id']}/thumbnail/")).status_code == 404


async def test_a_thumbnail_follows_the_file_rights(
    client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    created = await _post(admin_client, issue, "Private project.", [_png("secret.png")])
    file_id = created.json()["attachments"][0]["id"]
    outsider = UserFactory.build(login="cmtf_outsider", status="active")
    db_session.add(outsider)
    await db_session.commit()

    resp = await client.get(f"/api/v1/attachments/{file_id}/thumbnail/", headers=await _bearer(client, outsider))
    assert resp.status_code == 404


async def test_an_undecodable_image_has_no_thumbnail(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    created = await _post(admin_client, issue, "Broken.", [("broken.png", io.BytesIO(b"not a png"), "image/png")])
    file_id = created.json()["attachments"][0]["id"]

    assert (await admin_client.get(f"/api/v1/attachments/{file_id}/thumbnail/")).status_code == 404


async def test_an_image_of_another_format_sent_as_png_has_no_thumbnail(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    """Only the PNG, JPEG, GIF and WebP decoders run, whatever type the client declared."""
    bmp = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(bmp, "BMP")
    bmp.seek(0)
    created = await _post(admin_client, issue, "Disguised.", [("disguised.png", bmp, "image/png")])
    file_id = created.json()["attachments"][0]["id"]

    assert (await admin_client.get(f"/api/v1/attachments/{file_id}/thumbnail/")).status_code == 404


async def test_the_page_shows_thumbnails_not_originals(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    created = await _post(admin_client, issue, "Look.", [_png("look.png"), _pdf()])
    image_id, pdf_id = (a["id"] for a in created.json()["attachments"])

    page = await admin_client.get(f"/issue/{issue.display_key}/")

    assert f'src="/api/v1/attachments/{image_id}/thumbnail/"' in page.text
    assert f'src="/api/v1/attachments/{image_id}/download/"' not in page.text
    assert f'data-url="/api/v1/attachments/{image_id}/download/"' in page.text
    assert f'href="/api/v1/attachments/{pdf_id}/download/" download' in page.text
    # A file sent with the comment is not repeated as a change line above it.
    assert "File look.png added" not in " ".join(page.text.split())

    partial = await admin_client.get(f"/partials/issues/{issue.display_key}/activity/")
    assert f'src="/api/v1/attachments/{image_id}/thumbnail/"' in partial.text


async def test_the_attachments_tab_lists_comment_files(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    created = await _post(admin_client, issue, "For the tab.", [_pdf("tab.pdf")])
    journal = await db_session.get(Journal, created.json()["id"])

    resp = await admin_client.get(f"/partials/issues/{issue.display_key}/attachments/")

    assert resp.status_code == 200
    assert "tab.pdf" in resp.text
    assert f'"comment": {{"journal_id": {journal.id}, "sequence": {journal.sequence}}}' in resp.text


async def test_a_private_note_keeps_its_files_out_of_history(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    note = Journal(
        issue_id=issue.id,
        project_id=issue.project_id,
        user_id=admin_client.state.user.id,
        notes="Private.",
        is_private=True,
        sequence=1,
    )
    db_session.add(note)
    await db_session.commit()

    resp = await admin_client.post(
        "/api/v1/attachments/",
        data={"container_type": "Journal", "container_id": str(note.id)},
        files={"file": _pdf("private.pdf")},
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["journal_id"] is None
    assert await _file_changes(db_session, issue) == []


async def test_the_editor_loads_the_comment_from_the_api(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    created = await _post(admin_client, issue, "Text **as written**.", [_pdf()])
    journal_id = created.json()["id"]

    resp = await admin_client.get(f"/api/v1/issues/{issue.display_key}/journals/{journal_id}/")

    assert resp.status_code == 200, resp.text
    assert resp.json()["notes"] == "Text **as written**."
    assert [a["filename"] for a in resp.json()["attachments"]] == ["report.pdf"]
    # The page does not carry the raw text a second time for the editor.
    page = await admin_client.get(f"/issue/{issue.display_key}/")
    assert "Text **as written**." not in page.text

    entry = Journal(issue_id=issue.id, project_id=issue.project_id, user_id=admin_client.state.user.id, sequence=9)
    db_session.add(entry)
    await db_session.commit()
    assert (await admin_client.get(f"/api/v1/issues/{issue.display_key}/journals/{entry.id}/")).status_code == 404


# ---------------------------------------------------------------------------
# Review fixes: edit rights in bulk, files on disk, locking, private notes
# ---------------------------------------------------------------------------


def _upload_file(name: str, content: bytes, content_type: str) -> UploadFile:
    return UploadFile(file=io.BytesIO(content), filename=name, headers=Headers({"content-type": content_type}))


async def test_edit_rights_take_the_same_queries_for_any_number_of_comments(
    db_session: AsyncSession, issue: Issue
) -> None:
    author = await _member(db_session, issue, "cmtf_counted", ["view_issues", "add_issue_notes", "edit_own_notes"])
    other = UserFactory.build(login="cmtf_counted_other", status="active")
    db_session.add(other)
    await db_session.flush()
    journals = [
        Journal(
            issue_id=issue.id,
            project_id=issue.project_id,
            user_id=author.id if n % 2 else other.id,
            notes=f"Comment {n}",
            sequence=n,
        )
        for n in range(1, 13)
    ]
    db_session.add_all(journals)
    await db_session.commit()
    service = CommentService()

    async def counted(subset: list[Journal]) -> tuple[set[int], int]:
        clear_role_cache(db_session)
        with recorded_statements(db_session) as statements:
            ids = await service.editable_ids(db_session, author, issue.project_id, subset)
        return ids, len(statements)

    await counted(journals[:2])  # warm-up: the project row lands in the identity map
    two_ids, two_queries = await counted(journals[:2])
    all_ids, all_queries = await counted(journals)

    assert two_ids == {journals[0].id}
    assert all_ids == {j.id for j in journals if j.user_id == author.id}
    assert all_queries == two_queries <= 2


async def test_a_failed_edit_removes_the_files_it_wrote(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await _post(admin_client, issue, "Keep me.", [_pdf("old.pdf")])
    journal = await db_session.get(Journal, created.json()["id"])
    old_id = created.json()["attachments"][0]["id"]
    before = set(_stored_files(upload_dir))

    async def broken_delete(*args, **kwargs):
        raise RuntimeError("disk on fire")

    service = CommentService()
    monkeypatch.setattr(service._attachments, "delete", broken_delete)
    with pytest.raises(RuntimeError):
        await service.edit(
            db_session,
            issue,
            journal,
            admin_client.state.user,
            notes=None,
            files=[_upload_file("new.txt", b"new", "text/plain")],
            remove_attachment_ids=[old_id],
        )

    assert set(_stored_files(upload_dir)) == before


async def test_a_deleted_file_stays_on_disk_until_the_delete_is_committed(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, upload_dir: Path
) -> None:
    created = await _post(admin_client, issue, "Two files.", [_pdf("first.pdf"), _pdf("second.pdf")])
    first_id, second_id = (a["id"] for a in created.json()["attachments"])
    service = AttachmentService()

    first = await db_session.get(Attachment, first_id)
    first_path = upload_dir / first.disk_filename
    await service.delete(db_session, first)
    assert first_path.is_file()  # not committed yet
    await db_session.commit()
    assert not first_path.exists()

    second = await db_session.get(Attachment, second_id)
    second_path = upload_dir / second.disk_filename
    await service.delete(db_session, second)
    await db_session.rollback()
    assert second_path.is_file()  # the delete was rolled back, the file stays


async def test_a_file_removed_by_one_edit_is_not_removed_again(admin_client: AsyncClient, issue: Issue) -> None:
    created = await _post(admin_client, issue, "Two.", [_pdf("a.pdf"), _pdf("b.pdf")])
    journal_id = created.json()["id"]
    first_id = created.json()["attachments"][0]["id"]

    assert (await _patch(admin_client, issue, journal_id, remove=[first_id])).status_code == 200
    # A second edit naming the same file (as a concurrent one would, once it
    # gets the lock) finds it gone.
    assert (await _patch(admin_client, issue, journal_id, remove=[first_id])).status_code == 404


async def test_the_edit_takes_the_issue_lock_before_reading_the_files(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await _post(admin_client, issue, "Locked.", [_pdf()])
    journal = await db_session.get(Journal, created.json()["id"])
    service = CommentService()
    calls: list[str] = []
    real_lock, real_list = service._journals.lock_issue, service._attachments.list_for_container

    async def lock(*args, **kwargs):
        calls.append("lock")
        return await real_lock(*args, **kwargs)

    async def listing(*args, **kwargs):
        calls.append("list")
        return await real_list(*args, **kwargs)

    monkeypatch.setattr(service._journals, "lock_issue", lock)
    monkeypatch.setattr(service._attachments, "list_for_container", listing)
    await service.edit(db_session, issue, journal, admin_client.state.user, notes="Still locked.")

    assert calls == ["lock", "list"]


async def test_any_decoder_error_means_no_thumbnail(
    admin_client: AsyncClient, issue: Issue, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await _post(admin_client, issue, "Crafted.", [_png("crafted.png")])
    file_id = created.json()["attachments"][0]["id"]

    def crafted(source: Path, target: Path) -> None:
        raise ZeroDivisionError("division by zero in a decoder")

    monkeypatch.setattr(attachment_service, "_render_thumbnail", crafted)
    assert (await admin_client.get(f"/api/v1/attachments/{file_id}/thumbnail/")).status_code == 404


async def test_files_cannot_be_added_to_a_private_note_by_its_author(
    client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    author = await _member(db_session, issue, "cmtf_private", ["view_issues", "add_issue_notes", "edit_own_notes"])
    note = Journal(
        issue_id=issue.id, project_id=issue.project_id, user_id=author.id, notes="Only me.", is_private=True, sequence=1
    )
    db_session.add(note)
    await db_session.commit()
    headers = await _bearer(client, author)

    refused = await _patch(client, issue, note.id, headers=headers, files=[_pdf()])
    assert refused.status_code == 422, refused.text
    assert "private note" in refused.text
    assert (await _comment_files(db_session, note.id)) == []

    edited = await _patch(client, issue, note.id, headers=headers, notes="Only me, edited.")
    assert edited.status_code == 200, edited.text

    page = await client.get(f"/issue/{issue.display_key}/", headers=headers)
    assert "Files cannot be added to a private note." in page.text


@pytest.mark.parametrize("project_filter", [False, True])
@pytest.mark.parametrize("mode", ["keyword", pytest.param("semantic", marks=pytest.mark.vector_storage)])
async def test_admin_search_finds_issue_comment_file(
    admin_client: AsyncClient, db_session: AsyncSession, issue: Issue, project_filter: bool, mode: str
) -> None:
    created = await _post(admin_client, issue, "Supporting file.", [_pdf("calibration.pdf")])
    assert created.status_code == 201, created.text

    if mode == "semantic":
        from specivo.services.embedding_service import EmbeddingService
        from tests.integration.link_suggestion_helpers import default_model

        attachment = await db_session.scalar(
            select(Attachment).where(
                Attachment.container_type == "Journal", Attachment.container_id == created.json()["id"]
            )
        )
        assert attachment is not None
        model = await default_model(db_session, "comment-file-search")
        await EmbeddingService().embed_source(
            db_session, "attachment", attachment.id, issue.project_id, ["calibration.pdf"], model.id
        )
        await db_session.commit()

    params = {"q": "calibration", "scope": "attachments", "mode": mode}
    if project_filter:
        params["project_key"] = issue.project_key
    response = await admin_client.get("/api/v1/search/", params=params)

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["total_count"] == 1
    assert [(row["title"], row["subtitle"], row["project_key"]) for row in result["items"]] == [
        (issue.display_key, "calibration.pdf", issue.project_key)
    ]
