"""The incoming mail administration API: settings, message log, reprocessing, access rules.

- ``/admin/inbound-mail/settings/``: validation per field (reply address
  template, token lifetime, key generation, ``authserv`` ids), warnings, the
  audit event with only the changed keys, no restart needed, and a signed-in
  session for saving;
- the generic settings endpoint refuses ``mail_in.*`` keys;
- ``/admin/inbound-mail/messages/``: filters, cursor paging, detail, "Process
  again" (only a failed message whose raw file is kept), the purged raw file;
- every route of the area is for global administrators only;
- the original message of a comment (author, administrator, purged);
- the HTTP source: an over-size body before authentication, a full storage
  share, a duplicate.

What the security tests cover (trust snapshot, raw download session rule,
recipient redaction, header trust, comment original audit) is in
``test_inbound_mail_admin_security.py``.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.inbound_mail import storage
from specivo.services.inbound_mail.intake import record_unreadable
from specivo.services.inbound_mail.settings import load_mail_in_settings
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.inbound_mail import build_message, enable_mail_in, registered_handlers, run_pipeline
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.fixtures.inbound_mail_http import http_source, post_mail
from tests.integration.browser_session import browser_headers

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

SETTINGS_URL = "/api/v1/admin/inbound-mail/settings/"
MESSAGES_URL = "/api/v1/admin/inbound-mail/messages/"
TEMPLATE = "replies+{token}@example.org"
_MB = 1024 * 1024
_counter = itertools.count(1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _body(**changes: Any) -> dict[str, Any]:
    """A valid settings body; *changes* override single fields."""
    body: dict[str, Any] = {
        "enabled": True,
        "reply_enabled": True,
        "reply_address_template": TEMPLATE,
        "reply_project_default": "off",
        "reply_token_ttl_days": 30,
        "from_match": "required",
        "auth_results": "when_present",
        "authserv_ids": ["mx.example.org"],
        "rejection_notices": "on",
        "reply_key_generation": 1,
        "reply_key_previous_until": None,
        "confirm_generation_jump": False,
    }
    return body | changes


def _error(resp: Any) -> dict[str, Any]:
    return resp.json()["errors"][0]


async def _audit(db: AsyncSession, event_type: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event_type).order_by(SecurityAuditLog.id)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _log_row(
    db: AsyncSession, *, raw: bytes | None = None, received_at: datetime | None = None, **values: Any
) -> InboundMessage:
    """A committed message row; with *raw* the file is stored and named by the row."""
    n = next(_counter)
    digest = hashlib.sha256(f"admin-api-{n}-{os.getpid()}".encode()).hexdigest()
    path = None
    size = 0
    if raw is not None:
        sha = hashlib.sha256(raw).hexdigest()
        storage.write_raw(raw, sha)
        path, size, digest_raw = storage.file_name(sha), len(raw), sha
    else:
        digest_raw = digest
    row = InboundMessage(
        received_at=received_at or utcnow(),
        message_id_hash=digest,
        raw_sha256=digest_raw,
        raw_size=size,
        raw_path=path,
        **{"status": "processed", "processed_at": utcnow(), **values},
    )
    db.add(row)
    await db.commit()
    return row


async def _user(db: AsyncSession, **fields: Any) -> User:
    user = UserFactory.build(**fields)
    db.add(user)
    await db.flush()
    return user


# ---------------------------------------------------------------------------
# Settings: reading, saving, effect
# ---------------------------------------------------------------------------


async def test_the_settings_are_read_with_an_api_key_and_start_switched_off(admin_client: AsyncClient) -> None:
    resp = await admin_client.get(SETTINGS_URL)

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert (data["enabled"], data["reply_enabled"], data["reply_address_template"]) == (False, False, "")
    assert data["reply_key_generation"] == 1
    assert data["example_address"] is None
    assert data["log_retention_days"] == get_settings().mail_in_log_retention_days


async def test_saving_the_settings_needs_a_browser_session(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    resp = await admin_client.put(SETTINGS_URL, json=_body())

    assert (resp.status_code, _error(resp)["code"]) == (403, "api_key_not_allowed")
    assert (await load_mail_in_settings(db_session)).enabled is False
    assert await _audit(db_session, "mail_in_settings_changed") == []


async def test_saved_settings_apply_to_the_next_read_without_a_restart(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    resp = await admin_browser_client.put(
        SETTINGS_URL,
        json=_body(authserv_ids=["MX.Example.org", "  edge.example.org "], from_match="warn", reply_token_ttl_days=45),
    )

    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["example_address"] == "replies+" + "a" * 45 + "@example.org"
    assert out["example_length"] == len(out["example_address"])
    now_in_force = await load_mail_in_settings(db_session)
    assert now_in_force.enabled is True
    assert now_in_force.reply_address_template == TEMPLATE
    assert now_in_force.from_match == "warn"
    assert now_in_force.reply_token_ttl_days == 45
    assert now_in_force.authserv_ids == ("mx.example.org", "edge.example.org")
    again = await admin_browser_client.get(SETTINGS_URL)
    assert again.json()["authserv_ids"] == ["mx.example.org", "edge.example.org"]


async def test_the_audit_event_lists_only_the_keys_that_changed(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    first = await admin_browser_client.put(SETTINGS_URL, json=_body())
    assert first.status_code == 200, first.text
    second = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_token_ttl_days=45, rejection_notices="off"))
    assert second.status_code == 200, second.text

    first_event, second_event = await _audit(db_session, "mail_in_settings_changed")

    assert first_event.user_id == admin_browser_client.state.user.id  # type: ignore[attr-defined]
    assert first_event.details["changes"]["mail_in.enabled"] == {"old": "false", "new": "true"}
    assert first_event.details["changes"]["mail_in.reply_address_template"] == {"old": "", "new": TEMPLATE}
    assert second_event.details["changes"] == {
        "mail_in.reply_token_ttl_days": {"old": "30", "new": "45"},
        "mail_in.rejection_notices": {"old": "on", "new": "off"},
    }


async def test_saving_the_same_values_again_writes_no_audit_event(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    await admin_browser_client.put(SETTINGS_URL, json=_body())
    resp = await admin_browser_client.put(SETTINGS_URL, json=_body())

    assert resp.status_code == 200, resp.text
    assert len(await _audit(db_session, "mail_in_settings_changed")) == 1


async def test_a_refused_save_changes_and_audits_nothing(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_address_template="reply@example.org"))

    assert resp.status_code == 422, resp.text
    assert (await load_mail_in_settings(db_session)).enabled is False
    assert await _audit(db_session, "mail_in_settings_changed") == []


@pytest.mark.parametrize("missing", ["from_match", "auth_results", "reply_key_previous_until", "authserv_ids"])
async def test_a_body_that_leaves_out_a_setting_is_refused_and_resets_nothing(
    admin_browser_client: AsyncClient, db_session: AsyncSession, missing: str
) -> None:
    saved = await admin_browser_client.put(
        SETTINGS_URL,
        json=_body(
            from_match="warn",
            auth_results="required",
            reply_key_previous_until="2030-01-01T00:00:00+00:00",
            confirm_previous_key_grace=True,
        ),
    )
    assert saved.status_code == 200, saved.text
    partial = _body(from_match="warn", auth_results="required", reply_key_previous_until="2030-01-01T00:00:00+00:00")
    del partial[missing]

    resp = await admin_browser_client.put(SETTINGS_URL, json=partial)

    assert resp.status_code == 422, resp.text
    in_force = await load_mail_in_settings(db_session)
    assert in_force.from_match == "warn"
    assert in_force.auth_results == "required"
    assert in_force.authserv_ids == ("mx.example.org",)
    assert in_force.reply_key_previous_until == datetime(2030, 1, 1, tzinfo=UTC)
    assert len(await _audit(db_session, "mail_in_settings_changed")) == 1


async def test_the_same_previous_key_end_in_another_time_zone_is_no_change(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    in_bangkok = _body(reply_key_previous_until="2030-01-01T07:00:00+07:00", confirm_previous_key_grace=True)
    in_utc = _body(reply_key_previous_until="2030-01-01T00:00:00Z", confirm_previous_key_grace=True)
    first = await admin_browser_client.put(SETTINGS_URL, json=in_bangkok)
    again = await admin_browser_client.put(SETTINGS_URL, json=in_utc)

    assert first.status_code == 200, first.text
    assert again.status_code == 200, again.text
    assert len(await _audit(db_session, "mail_in_settings_changed")) == 1
    assert (await load_mail_in_settings(db_session)).reply_key_previous_until == datetime(2030, 1, 1, tzinfo=UTC)


async def test_the_generic_settings_endpoint_refuses_mail_in_keys(admin_client: AsyncClient) -> None:
    resp = await admin_client.patch("/api/v1/admin/settings/", json={"mail_in.enabled": "true"})

    assert resp.status_code == 422, resp.text
    error = _error(resp)
    assert error["code"] == "setting_managed_elsewhere"
    assert error["field"] == "mail_in.enabled"
    assert "/api/v1/admin/inbound-mail/settings/" in error["message"]


# ---------------------------------------------------------------------------
# Settings: reply address template
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "template",
    [
        "reply@example.org",
        "{token}+{token}@example.org",
        "reply@{token}.example.org",
        "reply+{token}@",
        "réply+{token}@example.org",
    ],
)
async def test_a_template_without_exactly_one_token_in_the_local_part_is_refused(
    admin_browser_client: AsyncClient, template: str
) -> None:
    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_address_template=template))

    assert resp.status_code == 422, resp.text
    assert _error(resp)["field"] == "reply_address_template"


async def test_a_template_that_can_render_the_notification_sender_is_refused(
    admin_browser_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "smtp_from", "notify+" + "a" * 45 + "@example.org")

    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_address_template="notify+{token}@example.org"))

    assert resp.status_code == 422, resp.text
    assert _error(resp)["field"] == "reply_address_template"
    assert "SMTP_FROM" in _error(resp)["message"]


@pytest.mark.parametrize("email", ["reply@example.org", "reply+" + "a" * 45 + "@example.org"])
async def test_a_template_that_lands_in_a_persons_mailbox_is_refused(
    admin_browser_client: AsyncClient, db_session: AsyncSession, email: str
) -> None:
    await _user(db_session, email=email)

    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_address_template="reply+{token}@example.org"))

    assert resp.status_code == 422, resp.text
    assert _error(resp)["field"] == "reply_address_template"
    assert "person" in _error(resp)["message"]


async def test_a_person_on_another_domain_does_not_block_a_template(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    await _user(db_session, email="reply@example.net")

    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_address_template="reply+{token}@example.org"))

    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Settings: token lifetime, key generation, servers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("days", [-1, 3651])
async def test_a_token_lifetime_outside_zero_to_the_maximum_is_refused(
    admin_browser_client: AsyncClient, days: int
) -> None:
    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_token_ttl_days=days))

    assert resp.status_code == 422, resp.text
    assert _error(resp)["field"] == "reply_token_ttl_days"


async def test_a_token_lifetime_longer_than_the_log_retention_is_refused(
    admin_browser_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_log_retention_days", 30)

    too_long = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_token_ttl_days=29))
    exactly = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_token_ttl_days=28))

    assert too_long.status_code == 422, too_long.text
    assert _error(too_long)["field"] == "reply_token_ttl_days"
    assert "MAIL_IN_LOG_RETENTION_DAYS" in _error(too_long)["message"]
    assert exactly.status_code == 200, exactly.text
    assert exactly.json()["log_retention_days"] == 30


async def test_a_token_lifetime_of_zero_never_expires_and_is_allowed_with_any_retention(
    admin_browser_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_log_retention_days", 30)

    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_token_ttl_days=0))

    assert resp.status_code == 200, resp.text
    assert (await load_mail_in_settings(db_session)).reply_token_ttl_days == 0


@pytest.mark.parametrize("generation", [0, -3, 1_000_001])
async def test_a_key_generation_outside_the_range_is_refused(
    admin_browser_client: AsyncClient, generation: int
) -> None:
    resp = await admin_browser_client.put(
        SETTINGS_URL, json=_body(reply_key_generation=generation, confirm_generation_jump=True)
    )

    assert resp.status_code == 422, resp.text
    assert _error(resp)["field"] == "reply_key_generation"


async def test_a_key_generation_jump_needs_confirmation_and_a_step_of_one_does_not(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    unconfirmed = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_key_generation=3))
    step = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_key_generation=2))
    confirmed = await admin_browser_client.put(
        SETTINGS_URL, json=_body(reply_key_generation=5, confirm_generation_jump=True)
    )
    back_unconfirmed = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_key_generation=4))
    back_one = await admin_browser_client.put(
        SETTINGS_URL, json=_body(reply_key_generation=4, confirm_generation_jump=True)
    )

    assert unconfirmed.status_code == 422, unconfirmed.text
    assert _error(unconfirmed)["field"] == "reply_key_generation"
    assert back_unconfirmed.status_code == 422, back_unconfirmed.text  # a decrease needs the confirmation too
    assert (step.status_code, confirmed.status_code, back_one.status_code) == (200, 200, 200)
    assert (await load_mail_in_settings(db_session)).reply_key_generation == 4


async def test_rotating_with_an_unconfirmed_deadline_clears_grace_and_audits_it(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    deadline = (utcnow() + timedelta(days=7)).isoformat()
    first = await admin_browser_client.put(
        SETTINGS_URL,
        json=_body(reply_key_generation=2, reply_key_previous_until=deadline, confirm_previous_key_grace=True),
    )
    assert first.status_code == 200, first.text
    assert datetime.fromisoformat(first.json()["reply_key_previous_until"]) == datetime.fromisoformat(deadline)

    body = _body(reply_key_generation=3, reply_key_previous_until=deadline)
    rotated = await admin_browser_client.put(SETTINGS_URL, json=body)
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["reply_key_generation"] == 3
    assert rotated.json()["reply_key_previous_until"] is None
    retried = await admin_browser_client.put(SETTINGS_URL, json=body)
    assert retried.status_code == 200, retried.text
    assert retried.json()["reply_key_previous_until"] is None

    _, rotation = await _audit(db_session, "mail_in_settings_changed")
    assert rotation.details["changes"] == {
        "mail_in.reply_key_generation": {"old": "2", "new": "3"},
        "mail_in.reply_key_previous_until": {"old": deadline, "new": ""},
    }


async def test_the_previous_key_end_must_carry_a_time_zone(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    naive = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_key_previous_until="2026-12-31T00:00:00"))
    aware = await admin_browser_client.put(
        SETTINGS_URL,
        json=_body(reply_key_previous_until="2026-12-31T00:00:00+07:00", confirm_previous_key_grace=True),
    )

    assert naive.status_code == 422, naive.text
    assert _error(naive)["field"] == "reply_key_previous_until"
    assert aware.status_code == 200, aware.text
    until = (await load_mail_in_settings(db_session)).reply_key_previous_until
    assert until == datetime(2026, 12, 30, 17, 0, tzinfo=UTC)
    cleared = await admin_browser_client.put(SETTINGS_URL, json=_body(reply_key_previous_until=None))
    assert cleared.status_code == 200, cleared.text
    assert (await load_mail_in_settings(db_session)).reply_key_previous_until is None


@pytest.mark.parametrize("ids", [["not a host!"], ["-leading.example.org"], [f"mx{i}.example.org" for i in range(21)]])
async def test_invalid_or_too_many_authserv_ids_are_refused(admin_browser_client: AsyncClient, ids: list[str]) -> None:
    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(authserv_ids=ids))

    assert resp.status_code == 422, resp.text


async def test_a_choice_outside_its_options_is_refused(admin_browser_client: AsyncClient) -> None:
    resp = await admin_browser_client.put(SETTINGS_URL, json=_body(from_match="sometimes"))

    assert resp.status_code == 422, resp.text


async def test_the_warnings_name_what_would_not_work(admin_browser_client: AsyncClient) -> None:
    resp = await admin_browser_client.put(
        SETTINGS_URL,
        json=_body(reply_address_template="", authserv_ids=[], from_match="off"),
    )

    assert resp.status_code == 200, resp.text
    warnings = " ".join(resp.json()["warnings"])
    assert "template" in warnings
    assert "No receiving server" in warnings
    assert "From address" in warnings
    quiet = await admin_browser_client.put(SETTINGS_URL, json=_body())
    assert not any("template" in w or "receiving server" in w for w in quiet.json()["warnings"])


# ---------------------------------------------------------------------------
# Message log: list, filters, paging
# ---------------------------------------------------------------------------


async def _source_row(db: AsyncSession, name: str = "Edge MTA") -> MailSource:
    source = MailSource(name=name, kind="http", token=os.urandom(8).hex(), is_active=True)
    db.add(source)
    await db.commit()
    return source


async def test_the_log_lists_newest_first_with_source_sender_and_issue(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _source_row(db_session)
    base = utcnow() - timedelta(hours=1)
    older = await _log_row(db_session, source_id=source.id, received_at=base, subject="Older")
    newer = await _log_row(db_session, source_id=source.id, received_at=base + timedelta(minutes=5), subject="Newer")

    resp = await admin_client.get(MESSAGES_URL, params={"source_id": source.id})

    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [item["id"] for item in items] == [newer.id, older.id]
    assert items[0]["source_name"] == "Edge MTA"
    assert items[0]["subject"] == "Newer"
    assert resp.json()["next_cursor"] is None


async def test_the_log_filters_by_status_reason_and_source(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    mine = await _source_row(db_session, "Mine")
    other = await _source_row(db_session, "Other")
    failed = await _log_row(db_session, source_id=mine.id, status="failed", reason="max_attempts")
    rejected = await _log_row(db_session, source_id=mine.id, status="rejected", reason="token_invalid")
    await _log_row(db_session, source_id=mine.id, status="rejected", reason="sender_mismatch")
    await _log_row(db_session, source_id=other.id, status="failed", reason="max_attempts")

    async def ids(**params: Any) -> list[int]:
        resp = await admin_client.get(MESSAGES_URL, params={"source_id": mine.id, **params})
        assert resp.status_code == 200, resp.text
        return [item["id"] for item in resp.json()["items"]]

    assert await ids(status="failed") == [failed.id]
    assert await ids(status="rejected", reason="token_invalid") == [rejected.id]
    assert await ids(reason="no_such_reason") == []
    assert len(await ids()) == 3


async def test_since_and_until_are_whole_days_in_utc(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    source = await _source_row(db_session)
    before = await _log_row(db_session, source_id=source.id, received_at=datetime(2026, 12, 1, 23, 59, 59, tzinfo=UTC))
    first = await _log_row(db_session, source_id=source.id, received_at=datetime(2026, 12, 2, 0, 0, 0, tzinfo=UTC))
    last = await _log_row(db_session, source_id=source.id, received_at=datetime(2026, 12, 2, 23, 59, 59, tzinfo=UTC))
    after = await _log_row(db_session, source_id=source.id, received_at=datetime(2026, 12, 3, 0, 0, 0, tzinfo=UTC))

    async def ids(**params: Any) -> list[int]:
        resp = await admin_client.get(MESSAGES_URL, params={"source_id": source.id, **params})
        assert resp.status_code == 200, resp.text
        return [item["id"] for item in resp.json()["items"]]

    assert await ids(since="2026-12-02", until="2026-12-02") == [last.id, first.id]
    assert await ids(since="2026-12-02") == [after.id, last.id, first.id]
    assert await ids(until="2026-12-02") == [last.id, first.id, before.id]


async def test_cursor_paging_walks_every_row_once_including_rows_with_the_same_time(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _source_row(db_session)
    base = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    stamps = [base, base, base - timedelta(minutes=1), base - timedelta(minutes=2), base - timedelta(minutes=2)]
    rows = [await _log_row(db_session, source_id=source.id, received_at=at) for at in stamps]
    expected = [row.id for row in sorted(rows, key=lambda r: (r.received_at, r.id), reverse=True)]

    seen: list[int] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {"source_id": source.id, "limit": 2}
        if cursor:
            params["cursor"] = cursor
        resp = await admin_client.get(MESSAGES_URL, params=params)
        assert resp.status_code == 200, resp.text
        page = resp.json()
        seen += [item["id"] for item in page["items"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert seen == expected
    assert pages == 3


@pytest.mark.parametrize(
    "cursor",
    [
        "not-a-cursor!!",
        base64.urlsafe_b64encode(b"2026-12-01T00:00:00|5").decode().rstrip("="),
        base64.urlsafe_b64encode(b"2026-12-01T00:00:00+00:00|five").decode().rstrip("="),
        base64.urlsafe_b64encode(b"no separator").decode().rstrip("="),
    ],
)
async def test_a_cursor_this_api_did_not_write_is_422(admin_client: AsyncClient, cursor: str) -> None:
    resp = await admin_client.get(MESSAGES_URL, params={"cursor": cursor})

    assert resp.status_code == 422, resp.text
    assert _error(resp)["field"] == "cursor"


@pytest.mark.parametrize(
    "params", [{"limit": 0}, {"limit": 201}, {"since": "yesterday"}, {"source_id": 0}, {"status": "x" * 21}]
)
async def test_invalid_filters_are_422(admin_client: AsyncClient, params: dict[str, Any]) -> None:
    resp = await admin_client.get(MESSAGES_URL, params=params)

    assert resp.status_code == 422, resp.text


async def test_the_detail_shows_the_log_and_hides_bookkeeping(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    row = await _log_row(
        db_session,
        status="rejected",
        reason="sender_mismatch",
        from_address="alex@example.com",
        envelope_from="alex@example.com",
        attempts=2,
        details={"reply_dedupe_key": "f" * 64, "skipped_attachments": 1},
    )

    resp = await admin_client.get(f"{MESSAGES_URL}{row.id}/")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert (data["status"], data["reason"], data["attempts"]) == ("rejected", "sender_mismatch", 2)
    assert data["details"] == {"skipped_attachments": 1}
    assert data["can_reprocess"] is False
    assert data["raw_kept"] is False
    assert (await admin_client.get(f"{MESSAGES_URL}999999999/")).status_code == 404


# ---------------------------------------------------------------------------
# Reprocessing
# ---------------------------------------------------------------------------


async def _failed_row(db: AsyncSession, raw: bytes | None = None, **values: Any) -> InboundMessage:
    fields = {
        "status": "failed",
        "reason": "max_attempts",
        "error": "handler raised",
        "attempts": 5,
        "next_attempt_at": None,
    } | values
    return await _log_row(db, raw=raw if raw is not None else build_message(), **fields)


async def test_a_failed_message_is_processed_again_from_the_start_and_audited(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    await enable_mail_in(db_session)
    sender = await _user(db_session)
    # What the failed attempt left behind; the new run starts without it.
    row = await _failed_row(db_session, handler="reply", trust_level="verified", sender_user_id=sender.id)
    listed = await admin_browser_client.get(MESSAGES_URL)
    assert next(item for item in listed.json()["items"] if item["id"] == row.id)["can_reprocess"] is True

    resp = await admin_browser_client.post(f"{MESSAGES_URL}{row.id}/reprocess/")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert (data["status"], data["reason"], data["attempts"], data["error"]) == ("received", None, 0, None)
    assert data["can_reprocess"] is False
    [event] = await _audit(db_session, "inbound_message_reprocessed")
    assert event.user_id == admin_browser_client.state.user.id  # type: ignore[attr-defined]
    assert event.details["inbound_message_id"] == row.id
    assert event.details["previous_reason"] == "max_attempts"
    with registered_handlers():
        result = await run_pipeline(db_session, row.id)
    assert result is not None and result.status == "ignored"
    refreshed = await db_session.get_one(InboundMessage, row.id, populate_existing=True)
    assert (refreshed.handler, refreshed.trust_level, refreshed.sender_user_id) == (None, None, None)
    assert refreshed.attempts == 1


@pytest.mark.parametrize("status", ["received", "processing", "processed", "rejected", "ignored"])
async def test_only_a_failed_message_can_be_processed_again(
    admin_browser_client: AsyncClient, db_session: AsyncSession, status: str
) -> None:
    row = await _log_row(db_session, raw=build_message(), status=status, reason=None)

    resp = await admin_browser_client.post(f"{MESSAGES_URL}{row.id}/reprocess/")

    assert resp.status_code == 422, resp.text
    unchanged = await db_session.get_one(InboundMessage, row.id, populate_existing=True)
    assert unchanged.status == status
    assert await _audit(db_session, "inbound_message_reprocessed") == []


async def test_a_failed_message_waiting_for_its_own_retry_is_not_forced_through(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    row = await _failed_row(db_session, next_attempt_at=utcnow() + timedelta(minutes=5), attempts=2)

    resp = await admin_browser_client.post(f"{MESSAGES_URL}{row.id}/reprocess/")

    assert resp.status_code == 422, resp.text
    assert (await db_session.get_one(InboundMessage, row.id, populate_existing=True)).attempts == 2


async def test_a_failed_message_whose_raw_file_is_gone_cannot_be_processed_again(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    row = await _log_row(db_session, status="failed", reason="raw_missing", attempts=1)

    resp = await admin_browser_client.post(f"{MESSAGES_URL}{row.id}/reprocess/")

    assert resp.status_code == 422, resp.text
    assert _error(resp)["field"] == "raw"
    assert (await admin_browser_client.get(f"{MESSAGES_URL}{row.id}/")).json()["can_reprocess"] is False


async def test_reprocessing_needs_a_browser_session_and_an_existing_message(
    admin_client: AsyncClient, admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    row = await _failed_row(db_session)

    with_key = await admin_client.post(f"{MESSAGES_URL}{row.id}/reprocess/")
    missing = await admin_browser_client.post(f"{MESSAGES_URL}999999999/reprocess/")

    assert (with_key.status_code, _error(with_key)["code"]) == (403, "api_key_not_allowed")
    assert missing.status_code == 404
    assert (await db_session.get_one(InboundMessage, row.id, populate_existing=True)).status == "failed"


async def test_the_raw_message_is_404_once_it_is_purged_or_its_file_is_gone(
    admin_browser_client: AsyncClient, db_session: AsyncSession, mail_in_storage
) -> None:
    kept = await _log_row(db_session, raw=build_message(body="Kept for now.\n"))
    ok = await admin_browser_client.get(f"{MESSAGES_URL}{kept.id}/raw/")
    assert ok.status_code == 200, ok.text

    purged = await _log_row(db_session, status="processed", reason=None)
    assert (await admin_browser_client.get(f"{MESSAGES_URL}{purged.id}/raw/")).status_code == 404

    assert kept.raw_path is not None
    (mail_in_storage / kept.raw_path).unlink()
    assert (await admin_browser_client.get(f"{MESSAGES_URL}{kept.id}/raw/")).status_code == 404


# ---------------------------------------------------------------------------
# Who may call what
# ---------------------------------------------------------------------------

_ADMIN_ROUTES = [
    ("GET", "/api/v1/admin/inbound-mail/settings/"),
    ("PUT", "/api/v1/admin/inbound-mail/settings/"),
    ("GET", "/api/v1/admin/inbound-mail/messages/"),
    ("GET", "/api/v1/admin/inbound-mail/messages/1/"),
    ("GET", "/api/v1/admin/inbound-mail/messages/1/raw/"),
    ("POST", "/api/v1/admin/inbound-mail/messages/1/reprocess/"),
    ("POST", "/api/v1/admin/mail-sources/1/purge-raw/"),
    ("POST", "/api/v1/admin/users/1/reply-addresses/revoke/"),
]


async def _call(client: AsyncClient, method: str, url: str):
    return await client.request(method, url, json=_body() if method == "PUT" else None)


@pytest.mark.parametrize(("method", "url"), _ADMIN_ROUTES)
async def test_a_user_who_is_not_an_administrator_is_refused_everywhere(
    auth_client: AsyncClient, db_session: AsyncSession, method: str, url: str
) -> None:
    row = await _failed_row(db_session)

    resp = await _call(auth_client, method, url.replace("/messages/1/", f"/messages/{row.id}/"))

    assert resp.status_code == 403, resp.text
    assert (await db_session.get_one(InboundMessage, row.id, populate_existing=True)).status == "failed"
    assert (await load_mail_in_settings(db_session)).enabled is False


@pytest.mark.parametrize(("method", "url"), _ADMIN_ROUTES)
async def test_an_anonymous_caller_is_refused_everywhere(client: AsyncClient, method: str, url: str) -> None:
    resp = await _call(client, method, url)

    assert resp.status_code == 401, resp.text


async def test_a_non_administrator_cannot_revoke_anothers_reply_addresses(
    auth_client: AsyncClient, db_session: AsyncSession
) -> None:
    target = await _user(db_session)
    epoch = target.mail_reply_epoch

    resp = await auth_client.post(f"/api/v1/admin/users/{target.id}/reply-addresses/revoke/")

    assert resp.status_code == 403, resp.text
    await db_session.refresh(target)
    assert target.mail_reply_epoch == epoch


# ---------------------------------------------------------------------------
# Revoking a user's reply addresses
# ---------------------------------------------------------------------------


async def test_an_admin_revokes_every_reply_address_of_a_user_and_it_is_audited(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    target = await _user(db_session)
    epoch = target.mail_reply_epoch

    resp = await admin_browser_client.post(f"/api/v1/admin/users/{target.id}/reply-addresses/revoke/")

    assert resp.status_code == 204, resp.text
    await db_session.refresh(target)
    assert target.mail_reply_epoch == epoch + 1
    [event] = await _audit(db_session, "mail_reply_addresses_revoked")
    assert event.user_id == admin_browser_client.state.user.id  # type: ignore[attr-defined]
    assert event.resource_id == target.id


async def test_revoking_reply_addresses_needs_a_browser_session_and_a_real_user(
    admin_client: AsyncClient, admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    target = await _user(db_session)
    epoch = target.mail_reply_epoch

    with_key = await admin_client.post(f"/api/v1/admin/users/{target.id}/reply-addresses/revoke/")
    missing = await admin_browser_client.post("/api/v1/admin/users/999999999/reply-addresses/revoke/")

    assert (with_key.status_code, _error(with_key)["code"]) == (403, "api_key_not_allowed")
    assert missing.status_code == 404
    await db_session.refresh(target)
    assert target.mail_reply_epoch == epoch
    assert await _audit(db_session, "mail_reply_addresses_revoked") == []


# ---------------------------------------------------------------------------
# A comment's original message
# ---------------------------------------------------------------------------


async def _commented_issue(db: AsyncSession, author: User, reader: User | None = None) -> tuple[Issue, Journal]:
    """A private project with one comment by *author*; *reader* may view its issues."""
    project = ProjectFactory.build(is_public=False)
    status = StatusFactory.build(name=f"Open {project.key}")
    priority = PriorityFactory.build(name=f"Normal {project.key}")
    role = Role(name=f"Viewers {project.key}", permissions=["view_issues"], issues_visibility="all")
    db.add_all([project, status, priority, role])
    await db.flush()
    tracker = TrackerFactory.build(name=f"Task {project.key}", default_status_id=status.id)
    db.add_all([tracker, EnabledModule(project_id=project.id, name="issue_tracking")])
    await db.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        author_id=author.id,
        status_id=status.id,
        priority_id=priority.id,
        tracker_id=tracker.id,
    )
    db.add(issue)
    await db.flush()
    journal = Journal(
        issue_id=issue.id, project_id=project.id, user_id=author.id, notes="Confirmed.", sequence=1, source="email"
    )
    db.add(journal)
    for user in {author.id: author, **({reader.id: reader} if reader else {})}.values():
        member = Member(project_id=project.id, user_id=user.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    return issue, journal


def _original(issue: Issue, journal: Journal) -> str:
    return f"/api/v1/issues/{issue.display_key}/journals/{journal.id}/original-message/"


async def test_a_reader_who_is_neither_the_author_nor_an_administrator_gets_403(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    author = await _user(db_session)
    reader = await _user(db_session)
    issue, journal = await _commented_issue(db_session, author, reader=reader)
    await _log_row(db_session, raw=build_message(body="Confirmed.\n"), journal_id=journal.id)

    headers = await browser_headers(client, reader.login)
    readable = await client.get(f"/api/v1/issues/{issue.display_key}/", headers=headers)
    resp = await client.get(_original(issue, journal), headers=headers)

    assert readable.status_code == 200, readable.text
    assert resp.status_code == 403, resp.text
    assert "Confirmed." not in resp.text


async def test_a_comment_that_did_not_come_by_mail_has_no_original(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    author = await _user(db_session)
    issue, journal = await _commented_issue(db_session, author)

    resp = await admin_browser_client.get(_original(issue, journal))

    assert resp.status_code == 404, resp.text


async def test_the_original_is_404_for_everyone_once_the_raw_file_is_purged(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    author = admin_browser_client.state.user  # type: ignore[attr-defined]
    issue, journal = await _commented_issue(db_session, author)
    await _log_row(db_session, journal_id=journal.id)  # the row stays, its file is gone

    as_author = await admin_browser_client.get(_original(issue, journal))

    assert as_author.status_code == 404, as_author.text
    other = await _user(db_session)
    _issue2, journal2 = await _commented_issue(db_session, other)
    await _log_row(db_session, journal_id=journal2.id)
    as_admin = await admin_browser_client.get(_original(_issue2, journal2))
    assert as_admin.status_code == 404, as_admin.text
    assert await _audit(db_session, "inbound_message_raw_read") == []


# ---------------------------------------------------------------------------
# The HTTP source
# ---------------------------------------------------------------------------


@pytest.fixture
async def mail_on(db_session: AsyncSession) -> None:
    await enable_mail_in(db_session)


async def _all_rows(db: AsyncSession) -> list[InboundMessage]:
    stmt = select(InboundMessage).order_by(InboundMessage.id).execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars().all())


@pytest.mark.usefixtures("mail_on")
async def test_an_over_size_body_is_refused_before_authentication_and_leaves_no_row(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    minted = await http_source(db_session)
    big = build_message(body="x" * (_MB + 10))

    wrong_secret = await post_mail(client, minted.token, big, "wrong-secret-value")
    no_secret = await post_mail(client, minted.token, big, None)
    unknown_token = await post_mail(client, "u" * 43, big, minted.secret)

    assert (wrong_secret.status_code, no_secret.status_code, unknown_token.status_code) == (401, 401, 404)
    assert await _all_rows(db_session) == []


@pytest.mark.usefixtures("mail_on")
async def test_an_authenticated_over_size_body_leaves_a_metadata_only_rejected_row(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mail_in_storage
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_max_message_mb", 1)
    minted = await http_source(db_session)
    big = build_message(message_id="<big-1@mail.example.com>", subject="Large attachment", body="x" * (_MB + 10))

    resp = await post_mail(client, minted.token, big, minted.secret)

    assert resp.status_code == 413, resp.text
    [row] = await _all_rows(db_session)
    assert (row.status, row.reason, row.raw_path, row.source_id) == ("rejected", "too_large", None, minted.source.id)
    assert row.subject == "Large attachment"
    assert not mail_in_storage.exists() or list(mail_in_storage.iterdir()) == []


@pytest.mark.usefixtures("mail_on")
async def test_a_redelivery_is_200_and_a_new_message_202(client: AsyncClient, db_session: AsyncSession) -> None:
    minted = await http_source(db_session)
    raw = build_message(message_id="<dup-1@mail.example.com>")

    first = await post_mail(client, minted.token, raw, minted.secret)
    second = await post_mail(client, minted.token, raw, minted.secret)

    assert (first.status_code, first.json()["status"]) == (202, "accepted")
    assert (second.status_code, second.json()["status"]) == (200, "duplicate")
    assert len(await _all_rows(db_session)) == 1


@pytest.mark.usefixtures("mail_on")
async def test_a_source_at_its_storage_share_answers_503_with_retry_after_and_others_are_unaffected(
    client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    full = await http_source(db_session, "Full source")
    free = await http_source(db_session, "Free source")
    patched = await admin_client.patch(f"/api/v1/admin/mail-sources/{full.source.id}/", json={"storage_share_mb": 0})
    assert patched.status_code == 200, patched.text

    refused = await post_mail(client, full.token, build_message(message_id="<share-1@mail.example.com>"), full.secret)
    accepted = await post_mail(client, free.token, build_message(message_id="<share-2@mail.example.com>"), free.secret)

    assert refused.status_code == 503, refused.text
    assert refused.headers["Retry-After"]
    assert accepted.status_code == 202, accepted.text
    [row] = await _all_rows(db_session)
    assert row.source_id == free.source.id


async def test_the_storage_share_is_changed_with_an_api_key_and_null_is_an_equal_share(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    minted = await http_source(db_session)
    url = f"/api/v1/admin/mail-sources/{minted.source.id}/"
    quota = get_settings().mail_in_storage_quota_mb

    set_share = await admin_client.patch(url, json={"storage_share_mb": 5})
    other_field = await admin_client.patch(url, json={"name": "Renamed"})
    equal = await admin_client.patch(url, json={"storage_share_mb": None})

    assert set_share.json()["storage_share_mb"] == 5
    assert other_field.json()["storage_share_mb"] == 5  # a field left out is left alone
    assert equal.json()["storage_share_mb"] is None
    for bad in (-1, quota + 1):
        refused = await admin_client.patch(url, json={"storage_share_mb": bad})
        assert refused.status_code == 422, refused.text
    events = await _audit(db_session, "mail_source_updated")
    assert [e.details.get("storage_share_mb") for e in events if "storage_share_mb" in e.details["changes"]] == [
        5,
        None,
    ]


async def test_an_unreadable_message_is_in_the_log_as_rejected_unreadable(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _source_row(db_session, "Mailbox")
    row_id = await record_unreadable(
        db_session, source_id=source.id, reference="INBOX:7:42", size=2048, header=b"Subject: Broken\r\n\r\n"
    )
    assert row_id is not None

    resp = await admin_client.get(f"{MESSAGES_URL}{row_id}/")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert (data["status"], data["reason"], data["raw_kept"], data["can_reprocess"]) == (
        "rejected",
        "unreadable",
        False,
        False,
    )
    assert data["subject"] == "Broken"
    assert data["source_name"] == "Mailbox"
    assert (await db_session.scalar(select(func.count()).select_from(InboundMessage))) == 1
