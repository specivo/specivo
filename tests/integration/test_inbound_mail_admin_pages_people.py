"""Incoming mail on the pages people use: issue comments, the project setting, the user admin page.

- Issue page: a "via e-mail" mark on comments that came by mail, and only on
  those; the "Original message" link for the comment's author and global
  administrators while the raw file is kept, for nobody else.
- Project settings: the reply-by-e-mail switch shows the project's choice
  (follow the instance default, on, off).
- User admin page: "Revoke reply addresses" moves the person's reply epoch
  and is audited.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.inbound_mail import build_message
from tests.integration.browser_session import browser_headers
from tests.integration.inbound_mail_pages_world import log_row, person, project_with_comments

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

MARK = 'data-testid="comment-via-email"'
LINK = 'data-testid="comment-original-message"'


def _comment_block(html: str, journal_id: int) -> str:
    """The part of the page that renders comment *journal_id*."""
    start = html.index(f'id="journal-{journal_id}"')
    nxt = html.find('class="journal-entry', start + 1)
    return html[start : nxt if nxt != -1 else len(html)]


async def test_only_comments_that_came_by_mail_carry_the_mark(client: AsyncClient, db_session: AsyncSession) -> None:
    author = await person(db_session)
    issue, mailed, typed = await project_with_comments(db_session, author, [])
    await log_row(db_session, raw=build_message(body="Confirmed on the staging site.\n"), journal_id=mailed.id)
    headers = await browser_headers(client, author.login)

    resp = await client.get(f"/issue/{issue.display_key}/", headers=headers)

    assert resp.status_code == 200, resp.text
    assert MARK in _comment_block(resp.text, mailed.id)
    assert MARK not in _comment_block(resp.text, typed.id)
    assert resp.text.count(MARK) == 1


@pytest.mark.parametrize("who", ["author", "admin"])
async def test_the_author_and_an_administrator_get_the_original_message_link(
    client: AsyncClient, db_session: AsyncSession, who: str
) -> None:
    author = await person(db_session)
    admin = await person(db_session, is_admin=True)
    issue, mailed, _typed = await project_with_comments(db_session, author, [])
    await log_row(db_session, raw=build_message(body="Confirmed on the staging site.\n"), journal_id=mailed.id)
    headers = await browser_headers(client, (author if who == "author" else admin).login)

    resp = await client.get(f"/issue/{issue.display_key}/", headers=headers)

    assert resp.status_code == 200, resp.text
    block = _comment_block(resp.text, mailed.id)
    assert LINK in block
    link = f"/api/v1/issues/{issue.display_key}/journals/{mailed.id}/original-message/"
    assert link in block
    download = await client.get(link, headers=headers)
    assert download.status_code == 200, download.text
    assert b"Confirmed on the staging site." in download.content


async def test_another_reader_sees_the_mark_but_no_link(client: AsyncClient, db_session: AsyncSession) -> None:
    author = await person(db_session)
    reader = await person(db_session)
    issue, mailed, _typed = await project_with_comments(db_session, author, [reader])
    await log_row(db_session, raw=build_message(body="Confirmed on the staging site.\n"), journal_id=mailed.id)
    headers = await browser_headers(client, reader.login)

    resp = await client.get(f"/issue/{issue.display_key}/", headers=headers)

    assert resp.status_code == 200, resp.text
    assert MARK in _comment_block(resp.text, mailed.id)
    assert LINK not in resp.text


async def test_no_link_once_the_raw_file_is_purged(client: AsyncClient, db_session: AsyncSession) -> None:
    author = await person(db_session)
    issue, mailed, _typed = await project_with_comments(db_session, author, [])
    await log_row(db_session, raw=None, journal_id=mailed.id)
    headers = await browser_headers(client, author.login)

    resp = await client.get(f"/issue/{issue.display_key}/", headers=headers)

    assert resp.status_code == 200, resp.text
    assert MARK in resp.text
    assert LINK not in resp.text


@pytest.mark.parametrize(("stored", "checked"), [(None, "follow"), (True, "on"), (False, "off")])
async def test_the_project_setting_shows_the_projects_choice(
    admin_browser_client: AsyncClient, db_session: AsyncSession, stored: bool | None, checked: str
) -> None:
    author = await person(db_session)
    issue, _mailed, _typed = await project_with_comments(db_session, author, [])
    project = (await db_session.execute(select(Project).where(Project.id == issue.project_id))).scalar_one()
    if stored is not None:
        project.settings = {**(project.settings or {}), "reply_by_email": stored}
        await db_session.commit()

    resp = await admin_browser_client.get(f"/projects/{project.key}/settings/")

    assert resp.status_code == 200, resp.text
    assert 'data-testid="reply-by-email-settings"' in resp.text
    assert f'data-choice="{checked}"' in resp.text
    radio = resp.text.split(f'data-testid="reply-by-email-{checked}"', 1)[0].rsplit("<input", 1)[1]
    assert " checked" in radio
    assert 'data-testid="reply-by-email-instance-off"' in resp.text


async def test_revoking_a_persons_reply_addresses_moves_their_epoch(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    target = await person(db_session)
    await db_session.commit()
    epoch = target.mail_reply_epoch
    page = await admin_browser_client.get(f"/admin/users/{target.id}/")
    assert 'data-testid="admin-user-revoke-reply"' in page.text

    resp = await admin_browser_client.post(f"/admin/users/{target.id}/mail-reply/revoke/", follow_redirects=True)

    assert resp.status_code == 200, resp.text
    assert 'data-testid="admin-user-mail-reply-revoked"' in resp.text
    await db_session.refresh(target)
    assert target.mail_reply_epoch == epoch + 1
    rows = (
        await db_session.execute(
            only_own_audit_rows(
                select(SecurityAuditLog).where(
                    SecurityAuditLog.event_type == "mail_reply_addresses_revoked",
                    SecurityAuditLog.resource_id == target.id,
                )
            )
        )
    ).scalars()
    assert len(list(rows)) == 1
