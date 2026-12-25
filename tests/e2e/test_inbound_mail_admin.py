"""E2E: an administrator sets up incoming mail and follows a reply from the log to the issue.

The administrator switches on incoming mail and reply by e-mail, adds an HTTP
source and copies its URL and secret. A reply to an issue notification is then
posted to that source, the worker's pipeline processes it, and the message log
shows it as processed with a link to the issue, where the new comment carries
the "via e-mail" mark.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import textwrap
from urllib.parse import urlparse

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker, db_value

pytestmark = [pytest.mark.e2e]

TEMPLATE = "replies+{token}@example.org"
REPLY_BODY = "Confirmed by e-mail: the delivery checklist is ready."

# Builds the project, the issue, a first comment and the administrator's membership, then mints a
# reply address for the administrator. Prints one JSON line with the issue reference and the address.
_WORLD_SCRIPT = textwrap.dedent(
    """
    import asyncio
    import json
    import sys

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from specivo.core import mail_reply_token
    from specivo.core.config import get_settings
    from specivo.core.utils import utcnow
    from specivo.models.member import Member, MemberRole
    from specivo.models.project import EnabledModule
    from specivo.models.role import Role
    from specivo.models.user import User
    from specivo.services.journal_service import JournalService
    from specivo.services.mail_reply_settings import get_reply_token_settings
    from tests.factories.issue import IssueFactory
    from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
    from tests.factories.project import ProjectFactory

    KEY, TEMPLATE = sys.argv[1], sys.argv[2]


    async def main():
        engine = create_async_engine(get_settings().database_url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                admin = (await db.scalars(select(User).where(User.login == "e2e_admin"))).one()
                project = ProjectFactory.build(
                    name=f"Mail reply {KEY}",
                    identifier=f"mail-reply-{KEY.lower()}",
                    key=KEY,
                    is_public=False,
                    settings={"reply_by_email": True},
                )
                status = StatusFactory.build(name=f"Ready for review {KEY}")
                priority = PriorityFactory.build(name=f"Reply priority {KEY}")
                role = Role(
                    name=f"Reply collaborators {KEY}",
                    permissions=["view_issues", "add_issue_notes"],
                    issues_visibility="all",
                )
                db.add_all([status, project, priority, role])
                await db.flush()
                tracker = TrackerFactory.build(name=f"Reply tracker {KEY}", default_status_id=status.id)
                db.add_all([tracker, EnabledModule(project_id=project.id, name="issue_tracking")])
                await db.flush()
                issue = IssueFactory.build(
                    project_id=project.id,
                    project_key=KEY,
                    sequence_number=1,
                    subject="Check the delivery checklist",
                    author_id=admin.id,
                    status_id=status.id,
                    priority_id=priority.id,
                    tracker_id=tracker.id,
                )
                db.add(issue)
                member = Member(project_id=project.id, user_id=admin.id)
                db.add(member)
                await db.flush()
                db.add(MemberRole(member_id=member.id, role_id=role.id))
                journal = await JournalService().add_comment(db, issue, admin, "Please confirm the checklist.")
                await db.commit()
                keys = (await get_reply_token_settings(db)).keys
                token = mail_reply_token.issue(
                    admin.id, issue.id, journal.id, admin.mail_reply_epoch, utcnow().date(), keys
                )
                address = mail_reply_token.address_for(token, TEMPLATE)
                print(json.dumps({"ref": issue.display_key, "address": address, "email": admin.email,
                                  "subject": issue.subject}))
        finally:
            await engine.dispose()


    asyncio.run(main())
    """
)

# What the worker does for one message: register the core handlers, then run the pipeline.
_PROCESS_SCRIPT = textwrap.dedent(
    """
    import asyncio
    import sys

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from specivo.core.config import get_settings
    from specivo.services.inbound_mail import pipeline, registry

    MESSAGE_ID = int(sys.argv[1])


    async def main():
        registry.register_core_handlers()
        engine = create_async_engine(get_settings().database_url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                await pipeline.process(db, MESSAGE_ID)
        finally:
            await engine.dispose()


    asyncio.run(main())
    """
)


def _run_python(script: str, *args: str) -> str:
    """Run *script* with ``uv run python -c`` in the server's environment; its stdout."""
    result = subprocess.run(
        ["uv", "run", "python", "-c", script, *args],
        env={**os.environ},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _build_world(key: str) -> dict:
    """A project that takes replies, an issue with a comment, the administrator as a member, a reply address."""
    out = _run_python(_WORLD_SCRIPT, key, TEMPLATE)
    return json.loads(out.strip().splitlines()[-1])


def _reply_mail(world: dict) -> bytes:
    """The administrator's answer to the notification, as a mail client would send it."""
    from specivo.testing.inbound_mail import build_message

    return build_message(
        message_id=f"<reply-{world['ref'].lower()}@mail.example.com>",
        from_addr=world["email"],
        to=world["address"],
        subject=f"Re: [{world['ref']}] {world['subject']}",
        body=REPLY_BODY + "\n",
    )


def test_set_up_incoming_mail_and_follow_a_reply_to_its_comment(
    admin_page: Page, e2e_server: str, api_client: httpx.Client
) -> None:
    page = admin_page
    page.set_viewport_size({"width": 1280, "height": 800})
    console = ConsoleErrorTracker().attach(page)

    # 1. Settings: incoming mail and reply by e-mail on, with a reply address template.
    page.goto("/admin/incoming-mail/")
    expect(page.get_by_test_id("im-settings-form")).to_be_visible()
    page.get_by_test_id("im-enabled").check()
    page.get_by_test_id("im-reply-enabled").check()
    page.get_by_test_id("im-template").fill(TEMPLATE)
    with page.expect_navigation():
        page.get_by_test_id("im-save").click()
    expect(page).to_have_url(re.compile(r"/admin/incoming-mail/\?notice=saved$"))
    expect(page.get_by_test_id("im-notice")).to_contain_text("Settings saved")
    expect(page.get_by_test_id("im-template")).to_have_value(TEMPLATE)
    expect(page.get_by_test_id("im-example")).to_contain_text("replies+")
    expect(page.get_by_test_id("im-enabled")).to_be_checked()
    expect(page.get_by_test_id("im-reply-enabled")).to_be_checked()

    # 2. Sources: an HTTP source, its URL and secret shown once.
    page.goto("/admin/incoming-mail/sources/")
    page.get_by_test_id("im-new-http-name").fill(f"Relay {unique_key()}")
    with page.expect_navigation():
        page.get_by_test_id("im-new-http-save").click()
    expect(page.get_by_test_id("im-minted")).to_be_visible()
    url = page.get_by_test_id("im-minted-url").input_value()
    secret = page.get_by_test_id("im-minted-secret").input_value()
    assert url.rstrip("/").rsplit("/", 1)[-1] and secret
    expect(page.get_by_test_id("im-source-row")).to_have_count(1)

    # 3. The world the reply needs, built where the server's database is.
    key = unique_key()
    world = _build_world(key)
    assert world["address"].startswith("replies+") and world["address"].endswith("@example.org")

    # 4. The mail server posts the reply to the source with the secret.
    posted = httpx.post(
        f"{e2e_server}{urlparse(url).path}",
        content=_reply_mail(world),
        headers={"Content-Type": "message/rfc822", "Authorization": f"Bearer {secret}"},
        timeout=15,
    )
    assert 200 <= posted.status_code < 300, posted.text
    message_id = db_value("SELECT id FROM inbound_messages WHERE subject LIKE $1", f"%[{world['ref']}]%")
    assert message_id is not None

    # 5. The worker's turn.
    _run_python(_PROCESS_SCRIPT, str(message_id))
    row_status = db_value("SELECT status FROM inbound_messages WHERE id = $1", message_id)
    reason = db_value("SELECT reason FROM inbound_messages WHERE id = $1", message_id)
    assert row_status == "processed", f"status={row_status} reason={reason}"

    # 6. The message log, the message, and the comment on the issue.
    page.goto("/admin/incoming-mail/messages/")
    row = page.get_by_test_id("im-log-row").filter(has_text=world["ref"])
    expect(row).to_have_count(1)
    expect(row.locator("[data-status='processed']")).to_be_visible()
    expect(row.get_by_role("link", name=world["ref"], exact=True)).to_be_visible()

    with page.expect_navigation():
        row.get_by_role("link", name=re.compile(re.escape(world["subject"]))).click()
    expect(page).to_have_url(re.compile(r"/admin/incoming-mail/messages/\d+/$"))
    expect(page.get_by_test_id("im-msg-subject")).to_contain_text(world["ref"])
    expect(page.get_by_test_id("im-msg-handler")).to_have_text("reply")
    expect(page.get_by_test_id("im-msg-from")).to_contain_text(world["email"])
    expect(page.get_by_test_id("im-msg-error")).to_have_count(0)

    with page.expect_navigation():
        page.get_by_test_id("im-msg-issue").click()
    expect(page).to_have_url(re.compile(rf"/issue/{world['ref']}/#journal-\d+$"))
    comment = page.locator("[id^='journal-']").filter(has_text=REPLY_BODY)
    expect(comment).to_have_count(1)
    expect(comment.get_by_test_id("comment-via-email")).to_be_visible()

    console.assert_no_errors()
