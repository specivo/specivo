"""Logs, audit rows and the delivery log of issue mirroring: no webhook secret and no outsider text in them.

Each test runs a whole path with distinctive markers in the title and body,
captures every log record (DEBUG and up, tracebacks included), and then reads
every audit row and delivery row back.
"""

from __future__ import annotations

import json
import logging

import pytest
from sqlalchemy import select

from specivo.models.issue_mirror import MirroredIssue
from specivo.models.member import Member, MemberRole
from specivo.models.repository import RepositoryDelivery
from specivo.models.role import ROLE_SYSTEM_KEY_ISSUE_MIRROR, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.permission_service import clear_role_cache
from tests.fixtures.forge_hooks import issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, connect, deliver, git_user, mirrored_issues, post_issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

TITLE_MARK = "zircontitlemark"
BODY_MARK = "obsidianbodymark"


def _payload(**changes):
    return issues_payload(title=f"Title {TITLE_MARK}", body=f"Body {BODY_MARK} with more text", **changes)


def _log_text(caplog) -> str:
    """Every captured record as the production handlers write it (their redacting filter applied)."""
    from specivo.core.logging import FeedTokenFilter

    redact = FeedTokenFilter()
    parts = []
    for record in caplog.records:
        redact.filter(record)
        parts.append(record.getMessage())
        if record.exc_info:
            parts.append(logging.Formatter().formatException(record.exc_info))
        if record.exc_text:
            parts.append(record.exc_text)
        parts.append(json.dumps({k: str(v) for k, v in record.__dict__.items() if k not in ("msg", "args")}))
    return "\n".join(parts)


async def _audit_text(db) -> str:
    rows = (await db.execute(select(SecurityAuditLog))).scalars().all()
    return "\n".join(json.dumps({c.name: str(getattr(row, c.key)) for c in row.__table__.columns}) for row in rows)


async def _delivery_text(db) -> str:
    rows = (await db.execute(select(RepositoryDelivery))).scalars().all()
    for row in rows:
        await db.refresh(row)
    return "\n".join(f"{row.status} {row.reason} {row.detail} {json.dumps(row.payload)}" for row in rows)


def _assert_clean(text: str, secret: str, *, where: str) -> None:
    assert secret not in text, f"the webhook secret is in the {where}"
    assert TITLE_MARK not in text, f"the outsider's title is in the {where}"
    assert BODY_MARK not in text, f"the outsider's body is in the {where}"


class TestNoSecretNoText:
    async def test_a_mirrored_issue_leaves_no_secret_or_text_behind(self, client, db_session, mirror, queued, caplog):
        caplog.set_level(logging.DEBUG)
        integration = await connect(client, db_session, mirror)
        secret = mirror.secrets[integration.id]
        await deliver(client, db_session, mirror, integration, _payload(), queued)
        # A change of it, and ignored ones: an action that is not mirrored and another repository's issue.
        await deliver(client, db_session, mirror, integration, _payload(action="edited"), queued)
        await post_issue(client, mirror, integration, _payload(action="labeled", number=9, issue_id=9))
        await post_issue(
            client, mirror, integration, _payload(repo="someone-else/widgets", repo_id=10, number=10, issue_id=10)
        )
        await db_session.commit()
        # Turning mirroring off and rotating nothing else.
        resp = await client.patch(
            f"/api/v1/projects/{mirror.project.key}/repositories/{integration.id}/",
            json={"settings": {"issue_mirror": {**block(mirror), "enabled": False}}},
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text

        _assert_clean(_log_text(caplog), secret, where="logs")
        _assert_clean(await _audit_text(db_session), secret, where="audit rows")
        _assert_clean(await _delivery_text(db_session), secret, where="delivery log")

    async def test_a_failed_delivery_leaves_no_text_behind(self, client, db_session, mirror, queued, caplog):
        caplog.set_level(logging.DEBUG)
        integration = await connect(client, db_session, mirror)
        secret = mirror.secrets[integration.id]
        git = await git_user(db_session)
        member = (
            await db_session.execute(
                select(Member).where(Member.user_id == git.id, Member.project_id == mirror.project.id)
            )
        ).scalar_one()
        role = (
            await db_session.execute(select(Role).where(Role.system_key == ROLE_SYSTEM_KEY_ISSUE_MIRROR))
        ).scalar_one()
        await db_session.execute(
            MemberRole.__table__.delete().where(MemberRole.member_id == member.id, MemberRole.role_id == role.id)
        )
        await db_session.commit()
        clear_role_cache(db_session)
        await deliver(client, db_session, mirror, integration, _payload(), queued)

        _assert_clean(_log_text(caplog), secret, where="logs")
        _assert_clean(await _delivery_text(db_session), secret, where="delivery log")

    async def test_a_database_error_on_create_leaves_no_text_in_logs(
        self, client, db_session, mirror, queued, caplog, monkeypatch
    ):
        """An error whose message quotes the row (a check violation) is logged without the row."""
        from sqlalchemy.exc import IntegrityError

        from specivo.services.issue_service import IssueService

        async def _fails(self, session, project, data, *args, **kwargs):
            raise IntegrityError(
                "INSERT INTO issues ...",
                {"subject": data.subject, "description": data.description},
                Exception(f'new row violates check constraint "ck_x"\nDETAIL:  Failing row contains ({data.subject}).'),
                hide_parameters=True,  # as the application's engines are created
            )

        caplog.set_level(logging.DEBUG)
        integration = await connect(client, db_session, mirror)
        monkeypatch.setattr(IssueService, "create", _fails)
        await deliver(client, db_session, mirror, integration, _payload(), queued)
        _assert_clean(_log_text(caplog), mirror.secrets[integration.id], where="logs")
        _assert_clean(await _delivery_text(db_session), mirror.secrets[integration.id], where="delivery log")


class TestRetention:
    async def test_deleting_the_issue_clears_the_reporter_and_link(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, _payload(), queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)
        admin_headers = await _admin_headers(client, db_session)
        resp = await client.delete(f"/api/v1/issues/{issue.display_key}/", headers=admin_headers)
        assert resp.status_code == 204, resp.text
        link = (await db_session.execute(select(MirroredIssue))).scalar_one()
        await db_session.refresh(link)
        assert (link.issue_id, link.reporter_login, link.reporter_association, link.external_url) == (
            None,
            None,
            None,
            None,
        )
        assert link.link_state == "issue_deleted"
        assert link.external_id  # kept for dedupe
        text = await _delivery_text(db_session)
        assert TITLE_MARK not in text and BODY_MARK not in text


async def _admin_headers(client, db):
    from tests.factories.user import AdminUserFactory

    admin = AdminUserFactory.build(login="ghm_audit_admin")
    db.add(admin)
    await db.commit()
    return await support.login_headers(client, "ghm_audit_admin")
