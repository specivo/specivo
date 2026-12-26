"""The Administration → Incoming mail pages: settings, sources, the message log, the dashboard tile.

- Every page and form of the section is for global administrators: a person
  gets 403, a visitor without a session is sent to sign in.
- Settings: a save stores the values and says so; a refused field answers
  422 with its message next to it and the fields as typed; a key generation
  that jumps needs the confirm box; the example reply address, its length
  and the log retention are shown.
- Sources: a new HTTP source's secret is in the answer to its creation only,
  never on a later page; a rotated secret likewise; an IMAP password is
  never rendered back, and an empty field keeps it.
- Messages: the filters the notifications link with, the "Older" cursor,
  header values escaped, "Process again" only where it applies.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import MailSource
from specivo.services.inbound_mail.settings import load_mail_in_settings
from specivo.testing.inbound_mail import build_message
from tests.integration.browser_session import browser_headers
from tests.integration.inbound_mail_pages_world import log_row, person

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("mail_in_storage"),
]

SECTION = "/admin/incoming-mail/"
SOURCES = SECTION + "sources/"
MESSAGES = SECTION + "messages/"
TEMPLATE = "replies+{token}@example.org"


def _settings_form(**changes: str) -> dict[str, str]:
    form = {
        "enabled": "1",
        "reply_enabled": "1",
        "reply_address_template": TEMPLATE,
        "reply_project_default": "off",
        "reply_token_ttl_days": "30",
        "from_match": "required",
        "auth_results": "when_present",
        "authserv_ids": "mx.example.org",
        "rejection_notices": "on",
        "reply_key_generation": "1",
        "reply_key_previous_until": "",
    }
    return form | changes


async def _source(db: AsyncSession, **fields: object) -> MailSource:
    source = MailSource(
        name=str(fields.pop("name", "Main mail server")),
        kind=str(fields.pop("kind", "http")),
        is_active=True,
        token=None,
        secret=None,
        config={},
        state={},
        trust_auth_results=False,
        **fields,
    )
    db.add(source)
    await db.commit()
    return source


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


_GETS = [SECTION, SOURCES, MESSAGES]
_POSTS = [SECTION, SOURCES + "http/", SOURCES + "imap/"]


async def test_a_person_who_is_not_an_administrator_gets_403_everywhere(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    member = await person(db_session)
    source = await _source(db_session)
    message = await log_row(db_session, raw=build_message())
    await db_session.commit()
    headers = await browser_headers(client, member.login)
    item_gets = [f"{SOURCES}{source.id}/", f"{MESSAGES}{message.id}/", f"{MESSAGES}{message.id}/raw/"]
    item_posts = [
        f"{SOURCES}{source.id}/{action}" for action in ("", "imap/", "test/", "rotate/", "purge/", "delete/")
    ] + [f"{MESSAGES}{message.id}/reprocess/", f"/admin/users/{member.id}/mail-reply/revoke/"]

    for path in [*_GETS, *item_gets]:
        resp = await client.get(path, headers=headers)
        assert resp.status_code == 403, (path, resp.status_code)
    for path in [*_POSTS, *item_posts]:
        resp = await client.post(path, data={"name": "Mine"}, headers=headers)
        assert resp.status_code == 403, (path, resp.status_code)
    assert (await db_session.get(MailSource, source.id)) is not None


async def test_a_visitor_without_a_session_is_sent_to_sign_in(client: AsyncClient) -> None:
    for path in _GETS:
        resp = await client.get(path)
        assert resp.status_code == 307, path
        assert resp.headers["location"].endswith("/login/")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


async def test_the_settings_page_shows_the_retention_next_to_the_lifetime(admin_browser_client: AsyncClient) -> None:
    resp = await admin_browser_client.get(SECTION)

    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "private, no-store"
    assert 'data-testid="im-settings-form"' in resp.text
    days = get_settings().mail_in_log_retention_days
    assert f"{days} days" in resp.text
    assert 'data-testid="im-confirm-jump"' not in resp.text


async def test_saving_the_settings_stores_them_and_shows_the_example_address(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    resp = await admin_browser_client.post(SECTION, data=_settings_form(), follow_redirects=False)

    assert resp.status_code == 303, resp.text
    page = await admin_browser_client.get(resp.headers["location"])
    values = await load_mail_in_settings(db_session)
    assert (values.enabled, values.reply_enabled, values.reply_address_template) == (True, True, TEMPLATE)
    assert values.reply_token_ttl_days == 30
    assert values.authserv_ids == ("mx.example.org",)
    example = "replies+" + "a" * 45 + "@example.org"
    assert 'data-testid="im-notice"' in page.text
    assert example in page.text
    assert f"{len(example)} characters" in page.text


async def test_a_refused_field_shows_its_message_and_keeps_what_was_typed(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    resp = await admin_browser_client.post(
        SECTION, data=_settings_form(reply_address_template="replies@example.org", reply_token_ttl_days="9999")
    )

    assert resp.status_code == 422, resp.text
    assert 'data-testid="im-error-reply_address_template"' in resp.text
    assert 'data-testid="im-error-reply_token_ttl_days"' in resp.text
    assert 'value="replies@example.org"' in resp.text
    assert 'aria-invalid="true"' in resp.text
    assert (await load_mail_in_settings(db_session)).enabled is False


async def test_a_key_generation_jump_needs_the_confirm_box(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    refused = await admin_browser_client.post(SECTION, data=_settings_form(reply_key_generation="3"))
    assert refused.status_code == 422, refused.text
    assert 'data-testid="im-confirm-jump"' in refused.text
    assert (await load_mail_in_settings(db_session)).reply_key_generation == 1

    confirmed = await admin_browser_client.post(
        SECTION, data=_settings_form(reply_key_generation="3", confirm_generation_jump="1"), follow_redirects=False
    )
    assert confirmed.status_code == 303, confirmed.text
    assert (await load_mail_in_settings(db_session)).reply_key_generation == 3


async def test_rotating_from_the_settings_page_clears_an_unconfirmed_grace_deadline(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = admin_browser_client.state.user  # type: ignore[attr-defined]
    admin.timezone = "Asia/Bangkok"
    await db_session.commit()
    deadline = (utcnow() + timedelta(days=7, hours=7)).strftime("%Y-%m-%dT%H:%M")
    first = await admin_browser_client.post(
        SECTION,
        data=_settings_form(
            reply_key_generation="2", reply_key_previous_until=deadline, confirm_previous_key_grace="1"
        ),
        follow_redirects=False,
    )
    assert first.status_code == 303, first.text
    page = await admin_browser_client.get(SECTION)
    assert f'value="{deadline}"' in page.text

    rotated = await admin_browser_client.post(
        SECTION,
        data=_settings_form(reply_key_generation="3", reply_key_previous_until=deadline),
        follow_redirects=False,
    )
    assert rotated.status_code == 303, rotated.text
    settings = await load_mail_in_settings(db_session)
    assert (settings.reply_key_generation, settings.reply_key_previous_until) == (3, None)
    page = await admin_browser_client.get(SECTION)
    assert f'value="{deadline}"' not in page.text


async def test_the_previous_generation_end_is_read_in_the_administrators_zone(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = admin_browser_client.state.user  # type: ignore[attr-defined]
    admin.timezone = "Asia/Bangkok"
    await db_session.commit()

    resp = await admin_browser_client.post(
        SECTION,
        data=_settings_form(
            reply_key_generation="2",
            reply_key_previous_until="2026-12-31T07:00",
            confirm_previous_key_grace="1",
        ),
        follow_redirects=False,
    )

    assert resp.status_code == 303, resp.text
    until = (await load_mail_in_settings(db_session)).reply_key_previous_until
    assert until == datetime(2026, 12, 31, 0, 0, tzinfo=UTC)
    page = await admin_browser_client.get(SECTION)
    assert 'value="2026-12-31T07:00"' in page.text


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


async def test_a_new_http_sources_secret_is_shown_once(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    created = await admin_browser_client.post(SOURCES + "http/", data={"name": "Main mail server"})

    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "private, no-store"
    source = (await db_session.execute(select(MailSource).where(MailSource.name == "Main mail server"))).scalar_one()
    assert 'data-testid="im-minted-secret"' in created.text
    assert source.token is not None
    assert source.token in created.text
    secret_field = created.text.split('id="im-minted-secret"', 1)[1]
    secret = secret_field.split('value="', 1)[1].split('"', 1)[0]
    assert len(secret) >= 32

    listing = await admin_browser_client.get(SOURCES)
    detail = await admin_browser_client.get(f"{SOURCES}{source.id}/")
    for page in (listing, detail):
        assert page.status_code == 200, page.text
        assert secret not in page.text
        assert source.token not in page.text
        assert 'data-testid="im-minted-secret"' not in page.text


async def test_rotating_the_secret_shows_the_new_one_once(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    created = await admin_browser_client.post(SOURCES + "http/", data={"name": "Relay"})
    assert created.status_code == 201, created.text
    source = (await db_session.execute(select(MailSource).where(MailSource.name == "Relay"))).scalar_one()

    rotated = await admin_browser_client.post(f"{SOURCES}{source.id}/rotate/")

    assert rotated.status_code == 200, rotated.text
    new_secret = rotated.text.split('id="im-rotated-secret"', 1)[1].split('value="', 1)[1].split('"', 1)[0]
    again = await admin_browser_client.get(f"{SOURCES}{source.id}/")
    assert new_secret not in again.text
    assert 'data-testid="im-rotated"' not in again.text


async def test_an_imap_password_is_never_rendered_and_an_empty_field_keeps_it(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    form = {
        "name": "Support mailbox",
        "host": "imap.example.com",
        "port": "",
        "tls": "tls",
        "username": "support@example.com",
        "password": "correct-horse-battery",
        "folder": "INBOX",
        "after_fetch": "seen",
        "move_to": "",
    }
    created = await admin_browser_client.post(SOURCES + "imap/", data=form, follow_redirects=False)
    assert created.status_code == 303, created.text
    source = (await db_session.execute(select(MailSource).where(MailSource.name == "Support mailbox"))).scalar_one()
    stored_secret = source.secret

    page = await admin_browser_client.get(f"{SOURCES}{source.id}/")
    assert page.status_code == 200, page.text
    assert "correct-horse-battery" not in page.text
    assert 'name="password" value=""' in page.text

    kept = await admin_browser_client.post(
        f"{SOURCES}{source.id}/imap/", data={**form, "password": "", "folder": "Support"}, follow_redirects=False
    )
    assert kept.status_code == 303, kept.text
    await db_session.refresh(source)
    assert source.config["folder"] == "Support"
    assert source.secret == stored_secret


async def test_a_refused_imap_form_keeps_the_fields_but_not_the_password(admin_browser_client: AsyncClient) -> None:
    resp = await admin_browser_client.post(
        SOURCES + "imap/",
        data={"name": "Broken", "host": "https://imap.example.com/", "username": "a", "password": "secret-value-1"},
    )

    assert resp.status_code == 422, resp.text
    assert 'data-testid="im-new-error-host"' in resp.text
    assert "secret-value-1" not in resp.text


async def test_editing_a_source_saves_its_share_and_trust_and_refuses_a_bad_share(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _source(db_session, name="Relay")
    path = f"{SOURCES}{source.id}/"

    saved = await admin_browser_client.post(
        path,
        data={"name": "Relay", "is_active": "1", "storage_share_mb": "50", "trust_auth_results": "1"},
        follow_redirects=False,
    )
    refused = await admin_browser_client.post(path, data={"name": "Relay mailbox", "storage_share_mb": "lots"})

    assert saved.status_code == 303, saved.text
    assert refused.status_code == 422, refused.text
    assert 'data-testid="im-src-error-storage_share_mb"' in refused.text
    # The refused form shows what was typed, not the stored values.
    assert 'value="Relay mailbox"' in refused.text
    assert 'value="lots"' in refused.text
    form = refused.text.split('data-testid="im-src-form"', 1)[1].split("</form>", 1)[0]
    assert "checked" not in form
    await db_session.refresh(source)
    assert (source.storage_share_mb, source.trust_auth_results) == (50, True)


async def test_a_sources_stored_mail_and_share_read_in_the_units_of_the_share_setting(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _source(db_session, name="Relay", storage_share_mb=512)
    raw = build_message(subject="Size check")
    await log_row(db_session, raw=raw, source_id=source.id)

    page = await admin_browser_client.get(f"{SOURCES}{source.id}/")

    stored = page.text.split('data-testid="im-source-stored">', 1)[1].split("</dd>", 1)[0]
    assert stored == f"{len(raw)} bytes of 512 MB"  # 512 MB as the setting means it, not 536.9 MB


async def test_purging_says_how_many_files_went_and_deleting_keeps_the_messages(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    source = await _source(db_session, name="Old relay")
    message = await log_row(db_session, raw=build_message(), source_id=source.id)

    purged = await admin_browser_client.post(f"{SOURCES}{source.id}/purge/", follow_redirects=True)
    assert purged.status_code == 200, purged.text
    assert "Removed 1 stored message file." in purged.text
    await db_session.refresh(message)
    assert message.raw_path is None

    deleted = await admin_browser_client.post(f"{SOURCES}{source.id}/delete/", follow_redirects=False)
    assert deleted.status_code == 303, deleted.text
    assert await db_session.scalar(select(MailSource.id).where(MailSource.id == source.id)) is None
    await db_session.refresh(message)
    assert message.source_id is None


async def test_the_sources_list_shows_health(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    await _source(db_session, name="Failing relay", consecutive_failures=4, last_error="Connection refused")

    resp = await admin_browser_client.get(SOURCES)

    assert resp.status_code == 200, resp.text
    assert "Failing relay" in resp.text
    assert "Connection refused" in resp.text
    assert "4 failures in a row" in resp.text


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


async def test_the_log_takes_the_filters_the_notifications_link_with(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    await log_row(db_session, subject="Re: Quarterly report", status="failed", reason="raw_missing")
    await log_row(db_session, subject="Re: Guessed address", status="rejected", reason="token_invalid")
    await log_row(db_session, subject="Re: Fine reply", status="processed")

    failed = await admin_browser_client.get(MESSAGES + "?status=failed")
    probing = await admin_browser_client.get(MESSAGES + "?reason=token_invalid")

    assert failed.status_code == probing.status_code == 200
    assert "Quarterly report" in failed.text and "Fine reply" not in failed.text
    assert "Guessed address" in probing.text and "Quarterly report" not in probing.text
    # Reasons read as names, in the rows and in the filter; the code stays in the link and the title.
    assert "Invalid reply address" in probing.text
    assert '<option value="token_invalid" selected>Invalid reply address</option>' in probing.text
    assert "Original message missing" in failed.text
    assert "<code>raw_missing</code>" not in failed.text


async def test_the_older_link_carries_the_cursor(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    now = utcnow()
    for n in range(51):
        await log_row(db_session, subject=f"Paging check {n:02d}", received_at=now - timedelta(minutes=n))

    first = await admin_browser_client.get(MESSAGES)
    assert 'data-testid="im-log-older"' in first.text
    older = first.text.split('data-testid="im-log-older"', 1)[0].rsplit('href="', 1)[1].split('"', 1)[0]
    assert "cursor=" in older
    second = await admin_browser_client.get(older.replace("&amp;", "&"))

    assert second.status_code == 200, second.text
    assert "Paging check 50" in second.text
    assert "Paging check 00" not in second.text
    bad = await admin_browser_client.get(MESSAGES + "?cursor=not-a-cursor")
    assert bad.status_code == 422


async def test_header_values_are_rendered_as_text(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    message = await log_row(
        db_session,
        subject="<script>alert(1)</script>",
        from_name='<img src=x onerror="alert(2)">',
        from_address="alex@example.com",
        message_id="<a@example.com>",
    )

    for path in (MESSAGES, f"{MESSAGES}{message.id}/"):
        resp = await admin_browser_client.get(path)
        assert resp.status_code == 200, resp.text
        assert "<script>alert(1)</script>" not in resp.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text
        assert '<img src=x onerror="alert(2)">' not in resp.text


async def test_process_again_is_offered_only_for_a_failed_message_whose_file_is_kept(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    failed = await log_row(db_session, raw=build_message(), status="failed", reason="raw_missing", subject="Retry me")
    done = await log_row(db_session, raw=build_message(message_id="<other@example.com>"), subject="Done")

    failed_page = await admin_browser_client.get(f"{MESSAGES}{failed.id}/")
    done_page = await admin_browser_client.get(f"{MESSAGES}{done.id}/")
    assert 'data-testid="im-msg-reprocess"' in failed_page.text
    assert 'data-testid="im-msg-raw"' in failed_page.text
    assert 'data-testid="im-msg-reprocess"' not in done_page.text
    reason = failed_page.text.split('data-testid="im-msg-reason"', 1)[1].split("</dd>", 1)[0]
    assert "Original message missing" in reason

    refused = await admin_browser_client.post(f"{MESSAGES}{done.id}/reprocess/")
    queued = await admin_browser_client.post(f"{MESSAGES}{failed.id}/reprocess/", follow_redirects=False)

    assert refused.status_code == 422, refused.text
    assert queued.status_code == 303, queued.text
    await db_session.refresh(failed)
    assert failed.status == "received"


async def test_download_raw_answers_the_file_as_an_attachment(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    raw = build_message(subject="Raw download check")
    message = await log_row(db_session, raw=raw)

    resp = await admin_browser_client.get(f"{MESSAGES}{message.id}/raw/")

    assert resp.status_code == 200, resp.text
    assert resp.content == raw
    assert resp.headers["content-disposition"].startswith("attachment;")


# ---------------------------------------------------------------------------
# Dashboard tile
# ---------------------------------------------------------------------------


async def test_the_dashboard_tile_counts_what_needs_a_look(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    ok = await admin_browser_client.get("/admin/")
    assert 'data-testid="admin-inbound-mail-ok"' in ok.text

    await _source(db_session, name="Down relay", consecutive_failures=5)
    await log_row(db_session, status="failed", reason="raw_missing")

    resp = await admin_browser_client.get("/admin/")

    assert resp.status_code == 200, resp.text
    assert 'data-testid="admin-inbound-mail-failing"' in resp.text
    assert "1 source failing" in resp.text
    assert "/admin/incoming-mail/messages/?status=failed" in resp.text
    assert 'data-testid="admin-inbound-mail-link"' in resp.text
