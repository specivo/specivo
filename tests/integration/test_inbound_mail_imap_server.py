"""The IMAP mail source end to end, against a real IMAP server (optional, ``serial``).

Needs the opt-in ``test-imap`` service (GreenMail) of ``docker-compose.test.yml``:

    docker compose -f docker-compose.test.yml --profile imap up -d test-imap

and ``SPECIVO_TEST_IMAP_PORT`` when it is not on 3143. Skipped when nothing
answers there. A message goes into the mailbox with IMAP ``APPEND`` (no SMTP),
the poller runs with the real ``imaplib`` client, and exactly one message is
stored; a second run stores nothing, and a wrong password is recorded.
"""

from __future__ import annotations

import imaplib
import os
import socket
import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.core.config import get_settings
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.setting import Setting
from specivo.services.inbound_mail.settings import ENABLED_KEY
from specivo.services.inbound_mail.sources.admin import MailSourceService
from specivo.services.inbound_mail.sources.imap import poll_source
from specivo.services.inbound_mail.sources.imap_client import ImapConfig
from specivo.testing.inbound_mail import build_message, enable_mail_in

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("mail_in_storage"),
]

_HOST = "127.0.0.1"
_PORT = int(os.environ.get("SPECIVO_TEST_IMAP_PORT", "3143"))
_USER = "poller"
_PASSWORD = "poller-pass"


def _server_up() -> bool:
    try:
        with socket.create_connection((_HOST, _PORT), timeout=1):
            return True
    except OSError:
        return False


@pytest.fixture
def imap_server(monkeypatch: pytest.MonkeyPatch) -> None:
    if not _server_up():
        pytest.skip(f"no IMAP server on {_HOST}:{_PORT} (docker compose --profile imap up -d test-imap)")
    # The test server is on loopback: an internal mail server, which the operator setting allows.
    monkeypatch.setattr(get_settings(), "mail_in_imap_allow_private_networks", True)


def _append(raw: bytes) -> None:
    client = imaplib.IMAP4(_HOST, _PORT, timeout=10)
    try:
        client.login(_USER, _PASSWORD)
        typ, _data = client.append("INBOX", None, None, raw)
        assert typ == "OK"
    finally:
        client.logout()


@pytest.fixture
async def session(db_engine: AsyncEngine):
    """A session that commits for real (the poller's per-source lock is on another connection)."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    created: list[int] = []
    async with factory() as db:
        yield db, created
        await db.rollback()
        await db.execute(delete(InboundMessage).where(InboundMessage.source_id.in_(created)))
        await db.execute(
            delete(SecurityAuditLog).where(
                SecurityAuditLog.resource_type == "mail_source", SecurityAuditLog.resource_id.in_(created)
            )
        )
        await db.execute(delete(MailSource).where(MailSource.id.in_(created)))
        # Remove the switch row itself: a serial test that adds it again must not meet a leftover.
        await db.execute(delete(Setting).where(Setting.key == ENABLED_KEY))
        await db.commit()


async def _source(db: AsyncSession, created: list[int], password: str) -> MailSource:
    config = ImapConfig(host=_HOST, port=_PORT, tls="none", username=_USER)
    source = await MailSourceService().create_imap(
        db, name=f"GreenMail {uuid.uuid4().hex[:6]}", config=config, password=password, actor=None
    )
    await db.commit()
    created.append(source.id)
    return source


@pytest.mark.usefixtures("imap_server")
async def test_a_message_appended_to_the_mailbox_is_stored_once(session, db_engine: AsyncEngine) -> None:
    db, created = session
    await enable_mail_in(db)
    source = await _source(db, created, _PASSWORD)
    marker = uuid.uuid4().hex
    _append(build_message(message_id=f"<imap-e2e-{marker}@mail.example.com>"))

    first = await poll_source(db, source.id, lock_engine=db_engine)
    second = await poll_source(db, source.id, lock_engine=db_engine)

    assert first.error is None, first.error
    assert second.error is None, second.error
    rows = (await db.execute(select(InboundMessage).where(InboundMessage.source_id == source.id))).scalars().all()
    mine = [r for r in rows if r.message_id == f"imap-e2e-{marker}@mail.example.com"]
    assert len(mine) == 1
    assert second.stored == 0


@pytest.mark.usefixtures("imap_server")
async def test_a_wrong_password_is_recorded_on_the_source(session, db_engine: AsyncEngine) -> None:
    db, created = session
    await enable_mail_in(db)
    source = await _source(db, created, "Not the password 9")

    result = await poll_source(db, source.id, lock_engine=db_engine)

    assert result.error is not None
    assert "Login failed" in result.error
    assert "Not the password 9" not in result.error
