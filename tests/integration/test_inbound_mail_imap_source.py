"""The IMAP mail source: the poller against a stub IMAP server (``tests/fixtures/inbound_mail_imap.py``).

One test per acceptance criterion first: fetched once; a crash between the
stored row and the after-fetch action gives a duplicate, never a second row
or a lost one; a new ``UIDVALIDITY`` loses and doubles nothing; an
oversized message is recorded from its header without downloading it; the
batch and the time budget end a run that the next one continues; failures
are recorded readably, without the password, and the other sources are
still polled; "test connection" fetches nothing. Then the after-fetch
actions, back-off, refusals that pause a source, the admin API and the
``poll`` command.
"""

from __future__ import annotations

import hashlib
import imaplib
import ssl
from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.cli import inbound_mail as cli
from specivo.core.config import get_settings
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.inbound_mail import parsing
from specivo.services.inbound_mail.sources import delivery, imap
from specivo.services.inbound_mail.sources.delivery import SourceBudgetError
from specivo.services.inbound_mail.sources.imap import check_connection, poll_all, poll_source
from specivo.testing.inbound_mail import build_message, enable_mail_in
from tests.fixtures.inbound_mail_imap import PASSWORD, USERNAME, FakeServer, imap_source

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage", "mail_on"),
]

_MB = 1024 * 1024


@pytest.fixture
async def mail_on(db_session: AsyncSession) -> None:
    await enable_mail_in(db_session)


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture(autouse=True)
def _internal_server_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stub stands for any server: no DNS lookup of imap.example.com (the address tests switch this off)."""
    monkeypatch.setattr(get_settings(), "mail_in_imap_allow_private_networks", True)


@pytest.fixture
def quick_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """A message may be passed as soon as it failed often enough (no wait of hours)."""
    monkeypatch.setattr(imap, "STUCK_MIN_SECONDS", 0)


def _resolving_to(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    from specivo.core import net_safety

    async def resolve(host: str, port: int) -> list[str]:
        return list(addresses)

    monkeypatch.setattr(get_settings(), "mail_in_imap_allow_private_networks", False)
    monkeypatch.setattr(net_safety, "system_resolver", resolve)


def _mail(n: int, *, body: str = "The shipment left the port this morning.\n", headers=()) -> bytes:
    return build_message(message_id=f"<imap-{n}@mail.example.com>", body=body, headers=headers)


async def _messages(db: AsyncSession) -> list[InboundMessage]:
    stmt = select(InboundMessage).order_by(InboundMessage.id).execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars().all())


async def _source(db: AsyncSession, source_id: int) -> MailSource:
    stmt = select(MailSource).where(MailSource.id == source_id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


async def _poll(db: AsyncSession, engine: AsyncEngine, server: FakeServer, source_id: int, **kwargs):
    return await poll_source(db, source_id, lock_engine=engine, connect=server.connector(), **kwargs)


# ---------------------------------------------------------------------------
# Acceptance criteria
# ---------------------------------------------------------------------------


async def test_new_messages_are_fetched_once(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    for n in (1, 2, 3):
        server.add(_mail(n))

    first = await _poll(db_session, db_engine, server, source.id)
    second = await _poll(db_session, db_engine, server, source.id)

    assert (first.stored, first.duplicates, first.error) == (3, 0, None)
    assert (second.stored, second.duplicates, second.error) == (0, 0, None)
    rows = await _messages(db_session)
    assert [r.message_id for r in rows] == [f"imap-{n}@mail.example.com" for n in (1, 2, 3)]
    assert {r.source_id for r in rows} == {source.id}
    assert len(server.fetched_bodies()) == 3
    assert all("\\Seen" in m.flags for m in server.folders["INBOX"].messages)
    fresh = await _source(db_session, source.id)
    assert fresh.state["last_uid"] == 3
    assert fresh.last_success_at is not None
    assert fresh.last_polled_at is not None
    assert (fresh.consecutive_failures, fresh.last_error) == (0, None)


async def test_a_crash_between_storing_and_the_after_fetch_action_gives_a_duplicate(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.add(_mail(2))
    server.fail_once["UID STORE 1"] = imaplib.IMAP4.abort("connection reset")

    crashed = await _poll(db_session, db_engine, server, source.id)

    assert crashed.stored == 1
    assert crashed.error is not None
    fresh = await _source(db_session, source.id)
    assert fresh.state["last_uid"] == 0, "the cursor must stay behind a message whose action did not run"
    assert "\\Seen" not in server.message(1).flags

    again = await _poll(db_session, db_engine, server, source.id)

    assert (again.stored, again.duplicates, again.error) == (1, 1, None)
    assert [r.message_id for r in await _messages(db_session)] == [
        "imap-1@mail.example.com",
        "imap-2@mail.example.com",
    ]
    assert "\\Seen" in server.message(1).flags
    assert (await _source(db_session, source.id)).state["last_uid"] == 2


async def test_a_new_uidvalidity_neither_loses_nor_doubles_mail(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.add(_mail(2))
    await _poll(db_session, db_engine, server, source.id)

    server.renumber()  # the mailbox was rebuilt: same mail, new UIDs
    server.add(_mail(3))
    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.stored, result.duplicates) == (1, 2)
    assert len(await _messages(db_session)) == 3
    fresh = await _source(db_session, source.id)
    assert fresh.state["uidvalidity"] == server.folders["INBOX"].uidvalidity
    assert fresh.state["last_uid"] == 3


async def test_another_folder_starts_the_cursor_over(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    await _poll(db_session, db_engine, server, source.id)
    server.add(_mail(2), folder="Archive")
    source.config = {**source.config, "folder": "Archive"}
    await db_session.commit()

    result = await _poll(db_session, db_engine, server, source.id)

    assert result.stored == 1
    assert (await _source(db_session, source.id)).state["mailbox"].endswith("/Archive")


async def test_an_oversized_message_is_recorded_from_its_header_without_its_body(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    source = await imap_source(db_session)
    big = _mail(1, body="x" * (_MB + 10) + "\n")
    server.add(big)
    server.add(_mail(2))

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.too_large, result.stored) == (1, 1)
    assert server.fetched_bodies() == [f"UID FETCH 2 (BODY.PEEK[]<0.{_MB + 1}>)"]
    assert "UID FETCH 1 (BODY.PEEK[HEADER]<0.262144>)" in server.commands
    large, small = await _messages(db_session)
    assert (large.status, large.reason, large.raw_path) == ("rejected", "too_large", None)
    assert large.raw_size == len(big)
    assert large.message_id == "imap-1@mail.example.com"
    assert small.status == "received"
    assert "\\Seen" in server.message(1).flags, "an oversized message is still acknowledged"

    again = await _poll(db_session, db_engine, server, source.id)
    assert (again.stored, again.too_large) == (0, 0)


async def test_a_run_stops_at_the_batch_size_and_the_next_one_continues(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_poll_batch", 2)
    source = await imap_source(db_session)
    for n in range(1, 6):
        server.add(_mail(n))

    runs = [await _poll(db_session, db_engine, server, source.id) for _ in range(3)]

    assert [(r.stored, r.stopped) for r in runs] == [(2, "batch"), (2, "batch"), (1, None)]
    assert len(await _messages(db_session)) == 5


async def test_a_run_stops_at_its_time_budget_and_the_next_one_continues(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_poll_source_seconds", 10)
    source = await imap_source(db_session)
    for n in (1, 2, 3):
        server.add(_mail(n))
    ticks = iter([0.0, 0.0, 0.0, 4.0, 11.0])  # budget start, the search, then one read per message

    first = await _poll(db_session, db_engine, server, source.id, clock=lambda: next(ticks))
    second = await _poll(db_session, db_engine, server, source.id)

    assert (first.stored, first.stopped) == (2, "time")
    assert (second.stored, second.stopped) == (1, None)


@pytest.mark.parametrize(
    ("password", "connect_error", "expected"),
    [
        ("Wrong horse 7", None, "Login failed"),
        (PASSWORD, ConnectionRefusedError(61, "Connection refused"), "Connection refused by imap.example.com:993"),
        (PASSWORD, TimeoutError("timed out"), "Timed out talking to imap.example.com:993"),
        (
            PASSWORD,
            ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
            "TLS certificate of imap.example.com:993 not accepted",
        ),
    ],
    ids=["wrong-password", "unreachable", "timeout", "tls"],
)
async def test_a_failure_is_recorded_readably_and_without_the_password(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    server: FakeServer,
    password: str,
    connect_error: BaseException | None,
    expected: str,
) -> None:
    source = await imap_source(db_session, password=password)
    server.connect_error = connect_error
    server.add(_mail(1))

    result = await _poll(db_session, db_engine, server, source.id)

    assert result.error is not None
    assert expected in result.error
    fresh = await _source(db_session, source.id)
    assert fresh.last_error == result.error
    assert password not in fresh.last_error
    assert fresh.consecutive_failures == 1
    assert fresh.last_success_at is None
    assert await _messages(db_session) == []


async def test_one_failing_source_does_not_stop_the_others(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    good_first = await imap_source(db_session, "First mailbox")
    broken = await imap_source(db_session, "Broken mailbox", password="Not the password 9")
    good_last = await imap_source(db_session, "Last mailbox", folder="Archive")
    server.add(_mail(1))
    server.add(_mail(2), folder="Archive")

    results = await poll_all(db_session, lock_engine=db_engine, run_seconds=60, connect=server.connector())

    by_id = {r.source_id: r for r in results}
    assert by_id[good_first.id].stored == 1
    assert by_id[broken.id].error is not None
    assert by_id[good_last.id].stored == 1


async def test_a_database_error_on_one_source_does_not_stop_the_others(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await imap_source(db_session, "First mailbox")
    second = await imap_source(db_session, "Second mailbox")
    server.add(_mail(1))
    real = imap._start

    async def flaky(session, source_id, *, force):
        if source_id == first.id:
            raise RuntimeError("boom")
        return await real(session, source_id, force=force)

    monkeypatch.setattr(imap, "_start", flaky)

    results = await poll_all(db_session, lock_engine=db_engine, run_seconds=60, connect=server.connector())

    assert {r.source_id: (r.stored, r.error) for r in results} == {
        first.id: (0, imap._INTERNAL_ERROR),
        second.id: (1, None),
    }
    failed = await _source(db_session, first.id)
    assert (failed.consecutive_failures, failed.last_error) == (1, imap._INTERNAL_ERROR)
    assert failed.last_polled_at is not None, "so the back-off applies to it too"


async def test_test_connection_logs_in_and_selects_without_fetching(
    db_session: AsyncSession, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.add(_mail(2))

    check = await check_connection(source, connect=server.connector())

    assert (check.ok, check.error, check.messages) == (True, None, 2)
    assert server.logins == 1
    assert not [c for c in server.commands if c.startswith("UID")]
    assert server.commands[-1] == "LOGOUT"
    fresh = await _source(db_session, source.id)
    assert (fresh.last_polled_at, fresh.state) == (None, {})


async def test_test_connection_reports_the_error(db_session: AsyncSession, server: FakeServer) -> None:
    source = await imap_source(db_session, password="Not the password 9")

    check = await check_connection(source, connect=server.connector())

    assert check.ok is False
    assert check.error is not None
    assert "Login failed" in check.error
    assert "Not the password 9" not in check.error


# ---------------------------------------------------------------------------
# After-fetch actions, envelope, refusals, back-off
# ---------------------------------------------------------------------------


async def test_move_moves_the_fetched_message(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session, after_fetch="move", move_to="Archive")
    server.add(_mail(1))

    await _poll(db_session, db_engine, server, source.id)

    assert server.folders["INBOX"].messages == []
    assert [m.raw for m in server.folders["Archive"].messages] == [_mail(1)]
    assert 'UID MOVE 1 "Archive"' in server.commands


async def test_without_move_a_move_is_a_copy_and_a_delete_of_that_message_only(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    server = FakeServer(capabilities=("IMAP4REV1", "AUTH=PLAIN", "UIDPLUS"))
    source = await imap_source(db_session, after_fetch="move", move_to="Archive")
    server.add(_mail(1))

    await _poll(db_session, db_engine, server, source.id)

    assert server.folders["INBOX"].messages == []
    assert len(server.folders["Archive"].messages) == 1
    assert "UID EXPUNGE 1" in server.commands


async def test_delete_without_uidplus_leaves_the_message_flagged_and_expunges_nothing(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    server = FakeServer(capabilities=("IMAP4REV1", "AUTH=PLAIN"))
    source = await imap_source(db_session, after_fetch="delete")
    server.add(_mail(1))

    result = await _poll(db_session, db_engine, server, source.id)

    assert result.stored == 1
    assert "\\Deleted" in server.message(1).flags
    assert not [c for c in server.commands if "EXPUNGE" in c]
    assert (await _poll(db_session, db_engine, server, source.id)).stored == 0


async def test_without_auth_plain_it_logs_in_with_login(db_session: AsyncSession, db_engine: AsyncEngine) -> None:
    server = FakeServer(capabilities=("IMAP4REV1",))
    source = await imap_source(db_session)
    server.add(_mail(1))

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.stored, result.error) == (1, None)
    assert "LOGIN" in server.commands


async def test_the_envelope_recipients_come_from_delivered_to(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1, headers=[("Delivered-To", "tracker+r1@example.com"), ("X-Original-To", "tracker@example.com")]))

    await _poll(db_session, db_engine, server, source.id)

    (row,) = await _messages(db_session)
    assert row.envelope_to == ["tracker+r1@example.com", "tracker@example.com"]


async def test_a_spent_budget_pauses_the_source_without_a_failure(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))

    async def spent(source_id: int) -> None:
        raise SourceBudgetError(1200)

    monkeypatch.setattr(delivery, "_spend_budget", spent)
    source_id = source.id

    result = await _poll(db_session, db_engine, server, source_id)

    assert (result.stored, result.stopped, result.error) == (0, "source_budget", None)
    fresh = await _source(db_session, source_id)
    assert fresh.consecutive_failures == 0
    assert fresh.last_error is not None
    assert "budget" in fresh.last_error
    assert fresh.state["last_uid"] == 0
    assert "\\Seen" not in server.message(1).flags
    assert await _messages(db_session) == []


async def test_incoming_mail_off_polls_nothing(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    await imap_source(db_session)
    server.add(_mail(1))
    await enable_mail_in(db_session, enabled=False)

    results = await poll_all(db_session, lock_engine=db_engine, run_seconds=60, connect=server.connector())

    assert results == []
    assert server.commands == []


async def test_inactive_and_http_sources_are_not_polled(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    source.is_active = False
    await db_session.commit()

    results = await poll_all(db_session, lock_engine=db_engine, run_seconds=60, connect=server.connector())
    direct = await _poll(db_session, db_engine, server, source.id)

    assert [r.source_id for r in results if r.source_id == source.id] == []
    assert direct.skipped == "inactive"
    assert server.commands == []


async def test_a_source_failing_again_and_again_backs_off(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session, password="Not the password 9")
    for _ in range(imap.BACKOFF_AFTER):
        await poll_all(db_session, lock_engine=db_engine, run_seconds=60, connect=server.connector())
    logins = len([c for c in server.commands if c.startswith("AUTHENTICATE")])

    skipped = await poll_all(db_session, lock_engine=db_engine, run_seconds=60, connect=server.connector())
    forced = await _poll(db_session, db_engine, server, source.id, force=True)

    assert logins == imap.BACKOFF_AFTER
    assert [r.skipped for r in skipped if r.source_id == source.id] == ["backoff"]
    assert forced.error is not None
    assert (await _source(db_session, source.id)).consecutive_failures == imap.BACKOFF_AFTER + 1


async def test_a_source_another_poller_holds_is_skipped(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    from specivo.core.lock_namespaces import LockNamespace
    from specivo.core.locks import try_advisory_lock

    source = await imap_source(db_session)
    server.add(_mail(1))

    async with try_advisory_lock(db_engine, int(LockNamespace.MAIL_IN_SOURCE_POLL), source.id) as held:
        assert held
        result = await _poll(db_session, db_engine, server, source.id)

    assert result.skipped == "busy"
    assert server.commands == []


async def test_an_unreadable_password_is_recorded_as_a_failure(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    source.secret = "not-a-secret-box-token"
    await db_session.commit()

    result = await _poll(db_session, db_engine, server, source.id)

    assert result.error is not None
    assert "password cannot be read" in result.error
    assert server.commands == []
    assert (await _source(db_session, source.id)).consecutive_failures == 1


# ---------------------------------------------------------------------------
# Admin API
# ---------------------------------------------------------------------------


def _create_body(**config: object) -> dict[str, object]:
    return {
        "name": "Support mailbox",
        "config": {"host": "imap.example.com", "username": USERNAME} | config,
        "password": PASSWORD,
    }


async def test_admin_creates_an_imap_source_and_never_reads_the_password_back(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    resp = await admin_browser_client.post("/api/v1/admin/mail-sources/imap/", json=_create_body())

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "imap"
    assert body["config"]["tls"] == "tls"
    assert body["config"]["folder"] == "INBOX"
    assert PASSWORD not in resp.text
    listed = await admin_browser_client.get("/api/v1/admin/mail-sources/")
    assert PASSWORD not in listed.text
    source = await _source(db_session, body["id"])
    assert source.secret is not None
    assert PASSWORD not in source.secret
    assert imap.password_of(source) == PASSWORD
    audit = (
        await db_session.execute(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "mail_source_created", SecurityAuditLog.resource_id == body["id"]
            )
        )
    ).scalar_one()
    assert PASSWORD not in str(audit.details)


async def test_an_api_key_may_not_create_or_redirect_an_imap_source(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await imap_source(db_session)

    created = await admin_client.post("/api/v1/admin/mail-sources/imap/", json=_create_body())
    changed = await admin_client.patch(
        f"/api/v1/admin/mail-sources/{source.id}/imap/", json={"password": "A new one 8"}
    )

    assert created.status_code == changed.status_code == 403


@pytest.mark.parametrize(
    "config",
    [
        {"tls": "plain"},
        {"host": "imaps://imap.example.com"},
        {"host": "imap.example.com/inbox"},
        {"after_fetch": "move"},
        {"after_fetch": "seen", "move_to": "Archive"},
        {"username": "poller\r\nA1 LOGOUT"},
        {"folder": "IN\r\nBOX"},
        {"verify": False},
    ],
    ids=[
        "unknown-tls",
        "scheme",
        "path",
        "move-without-folder",
        "move-to-without-move",
        "crlf-user",
        "crlf-folder",
        "extra",
    ],
)
async def test_invalid_imap_settings_are_refused(admin_browser_client: AsyncClient, config: dict[str, object]) -> None:
    resp = await admin_browser_client.post("/api/v1/admin/mail-sources/imap/", json=_create_body(**config))

    assert resp.status_code == 422, resp.text


async def test_a_new_host_needs_the_password_again(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    source = await imap_source(db_session)
    url = f"/api/v1/admin/mail-sources/{source.id}/imap/"
    moved = {"host": "imap.other.example.com", "username": USERNAME}

    without = await admin_browser_client.patch(url, json={"config": moved})
    plain = await admin_browser_client.patch(url, json={"config": {**source.config, "tls": "none"}})
    folder = await admin_browser_client.patch(url, json={"config": {**source.config, "folder": "Archive"}})
    with_password = await admin_browser_client.patch(url, json={"config": moved, "password": "Fresh tide 5"})

    assert without.status_code == plain.status_code == 422
    assert folder.status_code == 200, folder.text
    assert with_password.status_code == 200, with_password.text
    fresh = await _source(db_session, source.id)
    assert fresh.config["host"] == "imap.other.example.com"
    assert imap.password_of(fresh) == "Fresh tide 5"


async def test_the_http_routes_refuse_an_imap_source_and_the_reverse(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await imap_source(db_session)
    http = await admin_browser_client.post("/api/v1/admin/mail-sources/", json={"name": "Postfix pipe"})

    rotate = await admin_browser_client.post(f"/api/v1/admin/mail-sources/{source.id}/rotate-secret/")
    imap_on_http = await admin_browser_client.patch(
        f"/api/v1/admin/mail-sources/{http.json()['id']}/imap/", json={"password": "Fresh tide 5"}
    )
    test_http = await admin_browser_client.post(f"/api/v1/admin/mail-sources/{http.json()['id']}/test-connection/")

    assert rotate.status_code == imap_on_http.status_code == test_http.status_code == 422


@pytest.fixture
def fake_connect(monkeypatch: pytest.MonkeyPatch, server: FakeServer) -> Iterator[FakeServer]:
    monkeypatch.setattr(imap, "open_connection", server.connector())
    yield server


async def test_test_connection_route_answers_the_outcome(
    admin_client: AsyncClient, db_session: AsyncSession, fake_connect: FakeServer
) -> None:
    good = await imap_source(db_session)
    bad = await imap_source(db_session, "Other mailbox", password="Not the password 9")
    fake_connect.add(_mail(1))

    ok = await admin_client.post(f"/api/v1/admin/mail-sources/{good.id}/test-connection/")
    failed = await admin_client.post(f"/api/v1/admin/mail-sources/{bad.id}/test-connection/")

    assert ok.status_code == failed.status_code == 200
    assert ok.json() == {"ok": True, "error": None, "reason": None, "messages": 1}
    assert failed.json()["ok"] is False
    assert "Login failed" in failed.json()["error"]
    assert not [c for c in fake_connect.commands if c.startswith("UID")]


# ---------------------------------------------------------------------------
# The poll command
# ---------------------------------------------------------------------------


async def test_the_poll_command_polls_one_source_by_name(
    db_session: AsyncSession, db_engine: AsyncEngine, fake_connect: FakeServer
) -> None:
    await imap_source(db_session, "Support mailbox")
    fake_connect.add(_mail(1))

    status = await cli.poll(db_session, source_ref="Support mailbox", lock_engine=db_engine)
    unknown = await cli.poll(db_session, source_ref="No such mailbox", lock_engine=db_engine)

    assert (status, unknown) == (cli.EXIT_OK, cli.EXIT_FAILED)
    assert len(await _messages(db_session)) == 1


async def test_the_poll_command_fails_when_a_source_fails_or_mail_is_off(
    db_session: AsyncSession, db_engine: AsyncEngine, fake_connect: FakeServer
) -> None:
    await imap_source(db_session, "Broken mailbox", password="Not the password 9")

    failed = await cli.poll(db_session, source_ref=None, lock_engine=db_engine)
    await enable_mail_in(db_session, enabled=False)
    off = await cli.poll(db_session, source_ref=None, lock_engine=db_engine)

    assert failed == off == cli.EXIT_FAILED


# ---------------------------------------------------------------------------
# Where the poller connects
# ---------------------------------------------------------------------------


async def test_a_host_on_a_private_address_is_refused_without_connecting(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resolving_to(monkeypatch, "10.20.30.40")
    source = await imap_source(db_session)
    server.add(_mail(1))

    result = await _poll(db_session, db_engine, server, source.id)
    check = await check_connection(source, connect=server.connector())

    assert result.error is not None
    assert "MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS" in result.error
    assert (check.ok, check.reason) == (False, "blocked_address")
    assert server.connected_to == []
    assert (await _source(db_session, source.id)).consecutive_failures == 1


async def test_the_poller_connects_to_the_address_it_checked(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resolving_to(monkeypatch, "8.8.4.4")
    source = await imap_source(db_session)
    server.add(_mail(1))

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.stored, result.error) == (1, None)
    assert server.connected_to == ["8.8.4.4"]


async def test_test_connection_gives_a_reason_code(
    admin_client: AsyncClient, db_session: AsyncSession, fake_connect: FakeServer
) -> None:
    bad = await imap_source(db_session, password="Not the password 9")

    resp = await admin_client.post(f"/api/v1/admin/mail-sources/{bad.id}/test-connection/")

    assert resp.json()["reason"] == "login_failed"


# ---------------------------------------------------------------------------
# The size cap holds whatever the server says
# ---------------------------------------------------------------------------


@pytest.fixture
def one_mb_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)


def _big(n: int) -> bytes:
    return _mail(n, body="y" * (_MB + 5000) + "\n")


@pytest.mark.usefixtures("one_mb_cap")
async def test_a_server_that_understates_the_size_still_hits_the_cap(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    uid = server.add(_big(1))
    server.lie_about_size[uid] = 900

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.too_large, result.stored, result.error) == (1, 0, None)
    (row,) = await _messages(db_session)
    assert (row.status, row.reason, row.raw_path) == ("rejected", "too_large", None)
    assert row.raw_size > _MB
    assert row.message_id == "imap-1@mail.example.com"
    assert server.fetched_bodies() == [f"UID FETCH 1 (BODY.PEEK[]<0.{_MB + 1}>)"]
    # What is kept is the header block with its blank line, so a refusal notice knows it is complete.
    assert row.raw_sha256 == hashlib.sha256(parsing.header_prefix(_big(1))).hexdigest()


@pytest.mark.usefixtures("one_mb_cap")
async def test_a_server_that_ignores_the_range_is_cut_off_and_the_message_is_too_large(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    uid = server.add(_big(1))
    server.add(_mail(2))
    server.lie_about_size[uid] = 900
    server.ignore_partial = True

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.too_large, result.stored, result.error) == (1, 1, None)
    big, small = await _messages(db_session)
    assert (big.reason, big.raw_size > _MB, big.message_id) == ("too_large", True, "imap-1@mail.example.com")
    assert small.status == "received"
    assert server.logins == 2, "the connection the long literal broke is opened again"


@pytest.mark.usefixtures("one_mb_cap")
async def test_a_server_that_gives_no_size_is_read_with_a_bounded_fetch(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_big(1))
    server.add(_mail(2))
    server.no_sizes = True

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.too_large, result.stored, result.error) == (1, 1, None)
    assert server.fetched_bodies() == [
        f"UID FETCH 1 (BODY.PEEK[]<0.{_MB + 1}>)",
        f"UID FETCH 2 (BODY.PEEK[]<0.{_MB + 1}>)",
    ]


# ---------------------------------------------------------------------------
# Review follow-ups: refused literals on a real socket, too-large mail kept, unreadable answers
# ---------------------------------------------------------------------------


@pytest.fixture
def wire():
    from tests.fixtures.imap_socket_server import ScriptedImapServer

    servers: list[ScriptedImapServer] = []

    def start(messages: dict[int, bytes]) -> ScriptedImapServer:
        servers.append(ScriptedImapServer(messages))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


async def test_a_message_the_server_sends_too_much_of_is_passed_and_the_next_one_is_read(
    db_session: AsyncSession, db_engine: AsyncEngine, wire
) -> None:
    from tests.fixtures import imap_socket_server

    server = wire({1: _mail(1), 2: _mail(2)})
    server.huge.add(1)  # body and header both answered with a literal far over the cap
    source = await imap_source(
        db_session,
        host="127.0.0.1",
        port=server.port,
        tls="none",
        username=imap_socket_server.USERNAME,
        password=imap_socket_server.PASSWORD,
    )

    first = await poll_source(db_session, source.id, lock_engine=db_engine)
    second = await poll_source(db_session, source.id, lock_engine=db_engine)

    assert (first.too_large, first.stored, first.error) == (1, 1, None)
    assert (second.too_large, second.stored, second.error) == (0, 0, None)
    big, small = await _messages(db_session)
    assert (big.status, big.reason, big.raw_path) == ("rejected", "too_large", None)
    assert (big.from_address, big.subject) == (None, None), "no header of the message was read"
    assert small.message_id == "imap-2@mail.example.com"
    assert (await _source(db_session, source.id)).state["last_uid"] == 2
    assert server.seen == {1, 2}


@pytest.mark.parametrize("action", [{"after_fetch": "delete"}, {"after_fetch": "move", "move_to": "Archive"}])
async def test_a_too_large_message_is_only_marked_seen_never_moved_or_deleted(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    action: dict[str, str],
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    source = await imap_source(db_session, **action)
    server.add(_mail(1, body="z" * (_MB + 10) + "\n"))

    result = await _poll(db_session, db_engine, server, source.id)

    assert result.too_large == 1
    kept = server.message(1)
    assert kept is not None
    assert kept.flags == {"\\Seen"}
    assert server.folders["Archive"].messages == []


async def test_a_fetch_answered_in_an_unreadable_form_is_an_error_not_a_skip(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.unreadable.add(1)

    result = await _poll(db_session, db_engine, server, source.id)

    assert result.error is not None
    assert (await _source(db_session, source.id)).state["last_uid"] == 0
    assert await _messages(db_session) == []


async def test_a_large_mailbox_is_searched_in_windows(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.inbound_mail.sources import imap_client

    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 4)
    monkeypatch.setattr(get_settings(), "mail_in_poll_batch", 3)
    source = await imap_source(db_session)
    for n in range(1, 11):
        server.add(_mail(n))

    first = await _poll(db_session, db_engine, server, source.id)

    assert (first.stored, first.stopped) == (3, "batch")
    searches = [c for c in server.commands if "SEARCH" in c]
    assert searches == ["UID SEARCH UID 1:4 UNDELETED"]


async def test_a_too_large_message_read_again_as_a_duplicate_is_not_deleted(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    source = await imap_source(db_session, after_fetch="delete")
    server.add(_mail(1, body="z" * (_MB + 10) + "\n"))
    first = await _poll(db_session, db_engine, server, source.id)

    server.renumber()  # a new UIDVALIDITY: the same message is read again
    second = await _poll(db_session, db_engine, server, source.id)

    assert (first.too_large, second.duplicates) == (1, 1)
    kept = server.message(1)
    assert kept is not None, "a message whose body was never stored was deleted"
    assert "\\Deleted" not in kept.flags


async def test_a_duplicate_of_a_too_large_message_says_it_is_too_large(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.inbound_mail.parsing import header_block
    from specivo.services.inbound_mail.sources.delivery import deliver

    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    header = header_block(_mail(1))
    await deliver(db_session, header, source_id=None, size=2 * _MB)

    again = await deliver(db_session, header, source_id=None, size=2 * _MB)

    assert (again.duplicate, again.too_large) == (True, True)


async def test_an_empty_uid_range_moves_the_cursor_and_the_next_run_goes_on(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.inbound_mail.sources import imap_client

    monkeypatch.setattr(imap_client, "SEARCH_WINDOW", 4)
    monkeypatch.setattr(imap_client, "MAX_SEARCHES", 3)
    source = await imap_source(db_session)
    server.folders["INBOX"].next_uid = 40  # UIDs 1-39 are gone
    server.add(_mail(1))

    first = await _poll(db_session, db_engine, server, source.id)
    assert (first.stored, first.stopped, first.error) == (0, "searches", None)
    assert (await _source(db_session, source.id)).state["last_uid"] == 4 + 8 + 16

    second = await _poll(db_session, db_engine, server, source.id)
    assert (second.stored, second.stopped) == (1, None)
    assert (await _source(db_session, source.id)).state["last_uid"] == 40


async def test_an_oversized_message_whose_header_cannot_be_read_is_recorded_not_skipped(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.lie_about_size[1] = 2 * _MB
    server.unreadable.add(1)  # the header fetch comes back without a literal

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.too_large, result.error) == (1, None)
    [row] = await _messages(db_session)
    assert (row.reason, row.subject) == ("too_large", None)
    assert server.message(1).flags == {"\\Seen"}


@pytest.mark.usefixtures("quick_pass")
async def test_a_message_that_fails_again_and_again_is_passed_and_left_in_the_mailbox(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session, after_fetch="delete")
    server.add(_mail(1))
    server.add(_mail(2))
    server.unreadable.add(1)

    failures = [await _poll(db_session, db_engine, server, source.id, force=True) for _ in range(imap.STUCK_AFTER)]
    passed = await _poll(db_session, db_engine, server, source.id, force=True)

    assert all(f.error is not None and f.stored == 0 for f in failures)
    assert (passed.error, passed.stored, passed.passed) == (None, 1, [1])
    fresh = await _source(db_session, source.id)
    assert fresh.state["last_uid"] == 2
    assert "stuck" not in fresh.state
    assert fresh.state["passed"] == [1]  # kept after the next run clears the note
    assert "UID 1" in (fresh.last_error or "")
    kept = server.message(1)
    assert kept is not None and kept.flags == {"\\Seen"}  # never deleted, only marked seen


async def test_a_network_failure_never_counts_against_a_message(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    for _ in range(imap.STUCK_AFTER + 1):
        server.fail_once["UID FETCH 1 (BODY"] = imaplib.IMAP4.abort("connection reset")
        await _poll(db_session, db_engine, server, source.id, force=True)

    result = await _poll(db_session, db_engine, server, source.id, force=True)

    assert (result.stored, result.passed) == (1, [])


async def test_each_connection_lives_no_longer_than_the_run(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_poll_source_seconds", 40)
    monkeypatch.setattr(get_settings(), "mail_in_imap_command_seconds", 50.0)
    source = await imap_source(db_session)
    server.add(_mail(1))

    await _poll(db_session, db_engine, server, source.id)

    [lifetime] = server.lifetimes
    assert lifetime is not None
    # The run's budget, then the command running at its end may still take its own deadline.
    assert 80 < lifetime <= 40 + 50


async def test_a_failed_after_fetch_action_never_counts_against_the_message(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session, after_fetch="move", move_to="Missing")
    server.add(_mail(1))

    results = [await _poll(db_session, db_engine, server, source.id, force=True) for _ in range(imap.STUCK_AFTER + 1)]

    assert all(r.error is not None and r.passed == [] for r in results)
    assert (results[0].stored, results[-1].duplicates) == (1, 1)
    assert "stuck" not in (await _source(db_session, source.id)).state


async def test_a_server_side_refusal_never_counts_against_the_message(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    connector = server.connector()

    def busy(config, timeout, address, *, command_seconds=None, lifetime=None):
        connection = connector(config, timeout, address)
        answer = connection.uid

        def uid(command: str, *args: str):
            if command == "FETCH" and "BODY.PEEK[]" in args[-1]:
                return "NO", [b"[UNAVAILABLE] try again later"]
            return answer(command, *args)

        connection.uid = uid
        return connection

    for _ in range(imap.STUCK_AFTER + 1):
        result = await poll_source(db_session, source.id, lock_engine=db_engine, connect=busy, force=True)
        assert result.passed == []
    assert "stuck" not in (await _source(db_session, source.id)).state


@pytest.mark.usefixtures("quick_pass")
async def test_a_pass_is_noted_even_when_a_later_message_fails(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.add(_mail(2))
    server.unreadable.add(1)
    for _ in range(imap.STUCK_AFTER):
        await _poll(db_session, db_engine, server, source.id, force=True)
    server.unreadable.add(2)

    result = await _poll(db_session, db_engine, server, source.id, force=True)

    assert result.passed == [1]
    assert result.error is not None
    fresh = await _source(db_session, source.id)
    assert "UID 1" in (fresh.last_error or "")
    assert fresh.state["last_uid"] == 1


async def test_a_refused_size_batch_does_not_stall_the_mailbox(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.sizes_refused = True

    result = await _poll(db_session, db_engine, server, source.id)

    assert (result.stored, result.error) == (1, None)


@pytest.mark.usefixtures("quick_pass")
async def test_a_pass_whose_mark_seen_fails_still_moves_the_cursor(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.inbound_mail.sources.imap_client import Mailbox

    source = await imap_source(db_session)
    server.add(_mail(1))
    server.unreadable.add(1)
    for _ in range(imap.STUCK_AFTER):
        await _poll(db_session, db_engine, server, source.id, force=True)

    def broken(self, uid: int) -> None:
        raise OSError(54, "Connection reset by peer")

    monkeypatch.setattr(Mailbox, "mark_seen", broken)
    result = await _poll(db_session, db_engine, server, source.id, force=True)

    assert result.passed == [1]
    assert (await _source(db_session, source.id)).state["last_uid"] == 1


async def test_a_message_is_not_passed_before_it_failed_for_hours(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    server.unreadable.add(1)

    results = [await _poll(db_session, db_engine, server, source.id, force=True) for _ in range(imap.STUCK_AFTER + 2)]

    assert all(r.passed == [] for r in results)
    stuck = (await _source(db_session, source.id)).state["stuck"]
    assert (stuck["uid"], stuck["attempts"]) == (1, imap.STUCK_AFTER + 2)


@pytest.mark.usefixtures("quick_pass")
async def test_a_failed_reconnect_never_counts_against_the_message(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    source = await imap_source(db_session)
    server.add(_big(1))
    server.lie_about_size[1] = 900
    server.ignore_partial = True  # the body fetch is cut off, then the poller reconnects
    connector = server.connector()

    def connect(config, timeout, address, *, command_seconds=None, lifetime=None):
        if server.lifetimes:  # the reconnect: its SELECT is refused
            server.fail_once["SELECT"] = imaplib.IMAP4.error("SELECT command error: NO [b'try again']")
        return connector(config, timeout, address, command_seconds=command_seconds, lifetime=lifetime)

    for _ in range(imap.STUCK_AFTER + 1):
        server.lifetimes.clear()
        result = await poll_source(db_session, source.id, lock_engine=db_engine, connect=connect, force=True)
        assert result.error is not None and result.passed == []
    assert "stuck" not in (await _source(db_session, source.id)).state


async def test_noise_around_a_fetch_is_a_failure_not_a_message_too_large(
    db_session: AsyncSession, db_engine: AsyncEngine, wire
) -> None:
    from tests.fixtures import imap_socket_server

    server = wire({1: _mail(1)})
    server.many_untagged = 6000  # another client expunged thousands of messages meanwhile
    source = await imap_source(
        db_session,
        host="127.0.0.1",
        port=server.port,
        tls="none",
        username=imap_socket_server.USERNAME,
        password=imap_socket_server.PASSWORD,
    )

    result = await poll_source(db_session, source.id, lock_engine=db_engine)

    assert (result.too_large, result.stored) == (0, 0)
    assert result.error is not None
    assert await _messages(db_session) == []
    assert (await _source(db_session, source.id)).state.get("last_uid", 0) == 0


async def test_a_naive_since_in_old_state_never_breaks_the_poll(
    db_session: AsyncSession, db_engine: AsyncEngine, server: FakeServer
) -> None:
    source = await imap_source(db_session)
    server.add(_mail(1))
    await _poll(db_session, db_engine, server, source.id)
    fresh = await _source(db_session, source.id)
    fresh.state = {**fresh.state, "last_uid": 0, "stuck": {"uid": 1, "attempts": 9, "since": "2026-01-01T00:00:00"}}
    await db_session.commit()

    result = await _poll(db_session, db_engine, server, source.id)

    assert result.error is None
    assert result.passed == []
