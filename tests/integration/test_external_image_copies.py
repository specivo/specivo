"""The copy mode of the external images setting: the page, the serving route, the worker's try, the sweep."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.external_image_copy import ExternalImageCopy
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.setting import Setting
from specivo.services import external_image_copies as copies
from specivo.services import external_images as ei
from specivo.services.external_image_keys import copy_key, copy_src
from specivo.services.security_audit_service import AuditEvent
from specivo.services.settings_service import lock_settings_writes
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.web.pages import external_image_copies as route
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory

pytestmark = pytest.mark.integration

IMAGE = "https://other.example.net/charts/q3.png"
LISTED = "https://images.example.com/shots/login.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
COPY = ei.ExternalImagesPolicy(ei.ExternalImagesMode.COPY, (ei.parse_site("https://images.example.com"),))


async def _public(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class _Body(httpx.AsyncByteStream):
    """A body sent as a network stream would be (``content=`` is read and decoded at once)."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self):
        yield self.body


def _serving(body: bytes = PNG, code: int = 200, headers: dict[str, str] | None = None) -> httpx.MockTransport:
    return httpx.MockTransport(lambda _request: httpx.Response(code, headers=headers or {}, stream=_Body(body)))


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(copies, "store_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def roomy_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lift the per-minute admission limits (the instance-wide bucket is shared by every test); tests lower them."""
    monkeypatch.setattr(route, "NEW_URLS_PER_MINUTE", 10_000)
    monkeypatch.setattr(route, "all_new_urls_per_minute", lambda: 10_000)


async def _try(db: AsyncSession, key: str, **kwargs: object) -> copies.CopyOutcome | None:
    """Dispatch the due copies as the beat task does, then run the try of *key* (None when it was not due)."""
    due = dict(await copies.dispatch_due(db, 100))
    await db.commit()
    if key not in due:
        return None
    outcome = await copies.run_copy(db, key, due[key], **kwargs)  # type: ignore[arg-type]
    await db.commit()  # as the task does
    return outcome


async def _save_copy_mode(db: AsyncSession) -> None:
    await lock_settings_writes(db)
    existing = await db.scalar(select(Setting).where(Setting.key == ei.SETTING_KEY))
    if existing is None:
        db.add(Setting(key=ei.SETTING_KEY, value=COPY.to_json()))
    else:
        existing.value = COPY.to_json()
    await db.flush()
    ei.keep_policy(COPY)


@pytest_asyncio.fixture
async def issue(db_session: AsyncSession, admin_browser_client: AsyncClient) -> Issue:
    admin = admin_browser_client.state.user  # type: ignore[attr-defined]
    status = StatusFactory.build(name="ExtCopyNew", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="ExtCopyBug", default_status_id=status.id)
    priority = PriorityFactory.build(name="ExtCopyNormal", is_default=True, position=1)
    project = ProjectFactory.build(key="EXTCPY", identifier="extcpy")
    db_session.add_all([tracker, priority, project])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    row = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=admin.id,
        subject="Quarterly chart",
        description=f"![Q3 chart]({IMAGE})\n\n![Login]({LISTED})",
    )
    db_session.add(row)
    await db_session.commit()
    return row


def _leftover_parts(store: Path) -> list[Path]:
    return list(store.glob(".*.part"))


async def _row(db: AsyncSession, url: str = IMAGE) -> ExternalImageCopy | None:
    db.expire_all()
    return await db.scalar(select(ExternalImageCopy).where(ExternalImageCopy.key == copy_key(url)))


async def _failures(db: AsyncSession) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == AuditEvent.EXTERNAL_IMAGE_COPY_FAILED)
    return list((await db.execute(only_own_audit_rows(stmt))).scalars().all())


# --- the page ---------------------------------------------------------------


async def test_the_page_points_the_image_at_the_copy_and_keeps_listed_sites(
    admin_browser_client: AsyncClient, db_session: AsyncSession, issue: Issue
) -> None:
    await _save_copy_mode(db_session)
    resp = await admin_browser_client.get(f"/issue/{issue.display_key}/")
    assert resp.status_code == 200
    assert f'src="{IMAGE}"' not in resp.text
    assert f'src="{copy_src(IMAGE)}"' in resp.text
    assert f'src="{LISTED}"' in resp.text
    img_src = next(p.strip() for p in resp.headers["content-security-policy"].split(";") if "img-src" in p)
    assert img_src == "img-src 'self' data: https://images.example.com"  # never the copied site


# --- the route --------------------------------------------------------------


async def test_the_first_ask_records_the_url_without_fetching(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path
) -> None:
    await _save_copy_mode(db_session)
    resp = await admin_browser_client.get(copy_src(IMAGE))
    assert resp.status_code == 404
    assert resp.headers["cache-control"] == "no-store"
    row = await _row(db_session)
    assert row is not None and row.status == "pending" and row.url == IMAGE
    # A second ask while the try is under way records nothing more.
    assert (await admin_browser_client.get(copy_src(IMAGE))).status_code == 404
    assert len((await db_session.scalars(select(ExternalImageCopy))).all()) == 1


async def test_the_dispatcher_hands_out_a_batch_oldest_first_and_holds_it(
    db_session: AsyncSession, store: Path
) -> None:
    await _save_copy_mode(db_session)
    urls = [f"https://other.example.net/batch-{n}.png" for n in range(3)]
    for n, url in enumerate(urls):
        await copies.request_copy(db_session, copy_key(url), url, "user:1")
        row = await _row(db_session, url)
        assert row is not None
        row.next_attempt_at = utcnow() - timedelta(minutes=10 - n)
    await db_session.flush()

    first = await copies.dispatch_due(db_session, 2)
    assert [key for key, _until in first] == [copy_key(urls[0]), copy_key(urls[1])]
    second = await copies.dispatch_due(db_session, 2)
    assert [key for key, _until in second] == [copy_key(urls[2])]  # the first two are held
    assert await copies.dispatch_due(db_session, 2) == []

    # A hold that runs out (the task was lost) is handed out again.
    row = await _row(db_session, urls[0])
    assert row is not None
    row.next_attempt_at = utcnow() - timedelta(seconds=1)
    await db_session.flush()
    assert [key for key, _until in await copies.dispatch_due(db_session, 2)] == [copy_key(urls[0])]


async def test_a_stale_or_repeated_dispatch_does_nothing(db_session: AsyncSession, store: Path) -> None:
    key = await _pending(db_session)
    ((_key, until),) = await copies.dispatch_due(db_session, 10)
    await db_session.commit()
    assert await copies.run_copy(db_session, key, until - timedelta(seconds=1), resolver=_public) is None
    outcome = await copies.run_copy(db_session, key, until, transport=_serving(), resolver=_public)
    assert outcome is not None and outcome.status == "ok"
    assert await copies.run_copy(db_session, key, until, transport=_serving(), resolver=_public) is None


@pytest.mark.parametrize(
    "path",
    [
        copy_src(IMAGE).replace(copy_key(IMAGE), copy_key(IMAGE + "x")),  # key of another URL
        copy_src(IMAGE).split("?")[0],  # no URL
        copy_src(IMAGE).replace(copy_key(IMAGE), "../../etc/passwd"),
        copy_src(LISTED),  # a listed site loads directly, never through the copy
        copy_src("https://specivo.example.com/x.png").replace("specivo.example.com", "testserver"),
    ],
)
async def test_a_request_the_page_did_not_make_is_refused(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path, path: str
) -> None:
    await _save_copy_mode(db_session)
    assert (await admin_browser_client.get(path)).status_code == 404
    assert (await db_session.scalars(select(ExternalImageCopy))).all() == []


async def test_nothing_is_recorded_while_copy_mode_is_off(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path
) -> None:
    assert (await admin_browser_client.get(copy_src(IMAGE))).status_code == 404 and await _row(db_session) is None


async def test_a_visitor_without_an_account_gets_nothing(
    client: AsyncClient, db_session: AsyncSession, store: Path
) -> None:
    await _save_copy_mode(db_session)
    assert (await client.get(copy_src(IMAGE))).status_code == 404 and await _row(db_session) is None


async def test_a_stored_copy_is_served_as_an_image_only(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path
) -> None:
    await _save_copy_mode(db_session)
    key = copy_key(IMAGE)
    (store / key).write_bytes(PNG)
    db_session.add(ExternalImageCopy(key=key, url=IMAGE, status="ok", content_type="image/png", byte_size=len(PNG)))
    await db_session.commit()
    resp = await admin_browser_client.get(copy_src(IMAGE))
    assert resp.status_code == 200
    assert resp.content == PNG
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"] == 'inline; filename="external-image.png"'
    assert resp.headers["cache-control"].startswith("private")
    assert "sandbox" in resp.headers["content-security-policy"]


async def test_a_copy_whose_file_is_gone_is_copied_again(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path
) -> None:
    await _save_copy_mode(db_session)
    key = copy_key(IMAGE)
    db_session.add(ExternalImageCopy(key=key, url=IMAGE, status="ok", content_type="image/png", byte_size=10))
    await db_session.commit()
    assert (await admin_browser_client.get(copy_src(IMAGE))).status_code == 404
    row = await _row(db_session)
    assert row is not None and row.status == "pending"


# --- the worker's try -------------------------------------------------------


async def _pending(db: AsyncSession, url: str = IMAGE) -> str:
    await _save_copy_mode(db)
    await copies.request_copy(db, copy_key(url), url, "user:1")
    return copy_key(url)


async def test_a_try_stores_the_image_with_its_sniffed_type(db_session: AsyncSession, store: Path) -> None:
    key = await _pending(db_session)
    headers = {"content-type": "text/html"}
    outcome = await _try(db_session, key, transport=_serving(headers=headers), resolver=_public)
    assert outcome is not None and outcome.status == "ok"
    row = await _row(db_session)
    assert row is not None and row.status == "ok" and row.content_type == "image/png" and row.byte_size == len(PNG)
    assert (store / key).read_bytes() == PNG
    assert _leftover_parts(store) == []


async def test_a_try_does_nothing_outside_copy_mode(db_session: AsyncSession, store: Path) -> None:
    key = await _pending(db_session)
    await db_session.execute(Setting.__table__.update().where(Setting.key == ei.SETTING_KEY).values(value="{}"))
    assert await _try(db_session, key, transport=_serving(), resolver=_public) is None
    assert not (store / key).exists()


async def test_a_blocked_address_fails_for_good_and_is_audited(db_session: AsyncSession, store: Path) -> None:
    key = await _pending(db_session, "http://10.1.2.3/a.png")
    outcome = await _try(db_session, key, transport=_serving(), resolver=_public)
    assert outcome is not None and outcome.status == "blocked_address" and outcome.retry_in is None
    row = await _row(db_session, "http://10.1.2.3/a.png")
    assert row is not None and row.next_attempt_at is None
    audit = await _failures(db_session)
    assert [(a.details["host"], a.details["status"]) for a in audit] == [("10.1.2.3", "blocked_address")]
    # Failed for good: a later task does nothing.
    assert await _try(db_session, key, transport=_serving(), resolver=_public) is None


async def test_429_backs_off_then_fails_for_good_after_the_last_try(db_session: AsyncSession, store: Path) -> None:
    key = await _pending(db_session)
    busy = _serving(code=429, headers={"retry-after": "600"})
    outcome = await _try(db_session, key, transport=busy, resolver=_public)
    pauses = [outcome.retry_in if outcome else None]
    assert outcome is not None and outcome.status == "rate_limited"
    assert await _failures(db_session) == []
    for _ in range(copies.MAX_ATTEMPTS - 1):
        row = await _row(db_session)
        assert row is not None
        row.next_attempt_at = utcnow()
        outcome = await _try(db_session, key, transport=busy, resolver=_public)
        pauses.append(outcome.retry_in if outcome else None)
    # 60 s, 240 s, 960 s, each at least the 600 s the site asked for; the fourth try is the last.
    assert pauses == [600, 600, 960, None]
    assert outcome is not None and outcome.status == "failed"
    assert len(await _failures(db_session)) == 1


async def test_a_try_that_comes_early_is_a_duplicate_and_does_nothing(db_session: AsyncSession, store: Path) -> None:
    key = await _pending(db_session)
    await _try(db_session, key, transport=_serving(code=503), resolver=_public)
    assert await _try(db_session, key, transport=_serving(), resolver=_public) is None


async def test_the_quota_is_checked_before_each_write(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(copies, "quota_bytes", lambda: len(PNG) + 50)
    first = await _pending(db_session)
    assert (await _try(db_session, first, transport=_serving(), resolver=_public)).status == "ok"  # type: ignore[union-attr]
    second = await _pending(db_session, "https://other.example.net/b.png")
    outcome = await _try(db_session, second, transport=_serving(), resolver=_public)
    assert outcome is not None and outcome.status == "over_quota"
    assert not (store / second).exists()
    row = await _row(db_session, "https://other.example.net/b.png")
    assert row is not None and row.next_attempt_at is not None and row.next_attempt_at > utcnow()
    assert [a.details["status"] for a in await _failures(db_session)] == ["over_quota"]


async def test_an_image_over_the_attachment_limit_is_too_large(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(copies, "max_image_bytes", lambda: 100)
    key = await _pending(db_session)
    outcome = await _try(db_session, key, transport=_serving(), resolver=_public)
    assert outcome is not None and outcome.status == "too_large"


# --- the sweep --------------------------------------------------------------


async def _old_copy(db: AsyncSession, store: Path, url: str) -> str:
    key = copy_key(url)
    (store / key).write_bytes(PNG)
    long_ago = utcnow() - timedelta(days=copies.SWEEP_AFTER_DAYS + 1)
    db.add(ExternalImageCopy(key=key, url=url, status="ok", byte_size=len(PNG), last_seen_at=long_ago))
    await db.flush()
    return key


async def test_the_sweep_keeps_copies_a_text_still_holds(db_session: AsyncSession, store: Path, issue: Issue) -> None:
    held = await _old_copy(db_session, store, IMAGE)
    # Written as //host/path in the text: still counts.
    issue.description = "![chart](//other.example.net/charts/q3.png)"
    gone = await _old_copy(db_session, store, "https://gone.example.org/removed.png")
    fresh = copy_key("https://other.example.net/fresh.png")
    db_session.add(ExternalImageCopy(key=fresh, url="https://other.example.net/fresh.png", last_seen_at=utcnow()))
    await db_session.flush()

    assert await copies.sweep_unused_copies(db_session) == 1
    keys = set((await db_session.scalars(select(ExternalImageCopy.key))).all())
    assert held in keys and fresh in keys and gone not in keys
    assert (store / held).exists() and not (store / gone).exists()
    kept = await _row(db_session)
    assert kept is not None and kept.last_seen_at is not None and kept.last_seen_at > utcnow() - timedelta(minutes=1)


# --- the settings page and API ---------------------------------------------


async def test_the_form_offers_copy_mode_and_lists_failures(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    secret = f"{IMAGE}?token=s3cr3t-value"
    db_session.add(
        ExternalImageCopy(
            key=copy_key(secret), url=secret, status="not_image", attempts=1, last_error="The answer is not an image."
        )
    )
    await db_session.commit()
    resp = await admin_browser_client.get("/admin/settings/external-images/")
    assert 'data-testid="external-images-mode-copy"' in resp.text
    assert 'data-testid="external-images-failures"' in resp.text
    assert "other.example.net/charts/q3.png" in resp.text
    assert "s3cr3t-value" not in resp.text  # the query can carry a token
    saved = await admin_browser_client.post(
        "/admin/settings/external-images/", data={"mode": "copy", "sites": ""}, follow_redirects=False
    )
    assert saved.status_code == 303
    card = await admin_browser_client.get("/admin/settings/")
    assert "Images from other sites are copied into Specivo." in card.text


async def test_a_login_token_cannot_turn_copying_on(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    resp = await admin_client.put("/api/v1/admin/settings/external-images/", json={"mode": "copy", "sites": []})
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "api_key_not_allowed"
    assert (await ei.read_policy(db_session)).mode is ei.ExternalImagesMode.BLOCKED


# --- audit follow-ups -------------------------------------------------------


@pytest.mark.parametrize(
    "written",
    [
        "![chart](https://Other.Example.net/charts/q3\\.png)",  # a Markdown escape the key does not have
        '<img src="https:\\\\other.example.net\\charts\\q3.png">',  # backslashes browsers read as slashes
        "![chart](https://other.example.net/charts/q3.png?a=1&amp;b=2)",
    ],
)
async def test_the_sweep_keeps_a_copy_however_the_text_writes_its_url(
    db_session: AsyncSession, store: Path, issue: Issue, written: str
) -> None:
    held = await _old_copy(db_session, store, IMAGE)
    issue.description = written
    await db_session.flush()
    assert await copies.sweep_unused_copies(db_session) == 0
    assert held in set((await db_session.scalars(select(ExternalImageCopy.key))).all())


async def test_the_sweep_counts_recurring_task_templates(
    db_session: AsyncSession, store: Path, issue: Issue, admin_browser_client: AsyncClient
) -> None:
    from datetime import UTC, datetime

    from tests.factories.recurring_pattern import RecurringPatternFactory

    held = await _old_copy(db_session, store, IMAGE)
    issue.description = "No image here."
    pattern = RecurringPatternFactory.build(
        project_id=issue.project_id,
        author_id=issue.author_id,
        template_tracker_id=issue.tracker_id,
        template_description=f"![chart]({IMAGE})",
        dtstart=datetime(2026, 1, 5, tzinfo=UTC),
    )
    db_session.add(pattern)
    await db_session.flush()
    assert await copies.sweep_unused_copies(db_session) == 0
    assert held in set((await db_session.scalars(select(ExternalImageCopy.key))).all())


async def test_a_try_that_crashes_still_counts_and_the_url_fails_after_the_last(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await _pending(db_session)

    async def crash(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("worker died")

    monkeypatch.setattr(copies, "fetch_image", crash)
    for attempt in range(1, copies.MAX_ATTEMPTS + 1):
        with pytest.raises(RuntimeError):
            await _try(db_session, key)
        await db_session.rollback()
        row = await _row(db_session)
        assert row is not None and row.attempts == attempt
        row.next_attempt_at = utcnow()
        await db_session.commit()
    outcome = await _try(db_session, key)
    assert outcome is not None and outcome.status == "failed"
    assert [a.details["status"] for a in await _failures(db_session)] == ["failed"]


async def test_the_download_runs_with_no_transaction_open(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await _pending(db_session)
    seen: list[bool] = []
    real = copies.fetch_image

    async def watch(*args: object, **kwargs: object):
        seen.append(db_session.in_transaction())
        return await real(*args, transport=_serving(), resolver=_public)  # type: ignore[arg-type]

    monkeypatch.setattr(copies, "fetch_image", watch)
    outcome = await _try(db_session, key)
    assert outcome is not None and outcome.status == "ok"
    assert seen == [False]


async def _ask(client: AsyncClient, url: str) -> bool:
    """Ask for the copy of *url* through the route; whether a row for it exists afterwards is checked by callers."""
    return (await client.get(copy_src(url))).status_code == 404


async def _recorded(db: AsyncSession, *urls: str) -> list[bool]:
    return [await _row(db, url) is not None for url in urls]


async def test_new_urls_stop_being_recorded_while_too_many_wait(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _save_copy_mode(db_session)
    monkeypatch.setattr(copies, "MAX_WAITING", 1)
    second = "https://cdn.example.org/second.png"
    for url in (IMAGE, second):
        await _ask(admin_browser_client, url)
    assert await _recorded(db_session, IMAGE, second) == [True, False]


async def test_rows_sleeping_until_a_later_retry_do_not_count(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _save_copy_mode(db_session)
    monkeypatch.setattr(copies, "MAX_WAITING", 1)
    db_session.add(
        ExternalImageCopy(
            key=copy_key("https://slow.example.org/a.png"),
            url="https://slow.example.org/a.png",
            host="slow.example.org",
            status="rate_limited",
            next_attempt_at=utcnow() + timedelta(hours=1),
        )
    )
    await db_session.commit()
    await _ask(admin_browser_client, IMAGE)
    assert await _recorded(db_session, IMAGE) == [True]


async def test_one_reader_at_its_cap_does_not_block_another(
    admin_browser_client: AsyncClient,
    auth_client: AsyncClient,
    db_session: AsyncSession,
    store: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _save_copy_mode(db_session)
    monkeypatch.setattr(copies, "MAX_WAITING_PER_READER", 2)
    mine = [f"https://other.example.net/mine-{n}.png" for n in range(3)]
    theirs = "https://cdn.example.org/theirs.png"
    for url in mine:
        await _ask(admin_browser_client, url)
    await _ask(auth_client, theirs)
    assert await _recorded(db_session, *mine, theirs) == [True, True, False, True]


async def test_one_host_at_its_cap_does_not_block_another(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _save_copy_mode(db_session)
    monkeypatch.setattr(copies, "MAX_WAITING_PER_HOST", 1)
    same = ["https://other.example.net/one.png", "https://other.example.net/two.png"]
    other = "https://cdn.example.org/three.png"
    for url in (*same, other):
        await _ask(admin_browser_client, url)
    assert await _recorded(db_session, *same, other) == [True, False, True]


async def test_new_urls_are_admitted_below_the_drain_rate(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _save_copy_mode(db_session)
    monkeypatch.setattr(route, "NEW_URLS_PER_MINUTE", 2)
    urls = [f"https://other.example.net/limit-{n}.png" for n in range(4)]
    for url in urls:
        await _ask(admin_browser_client, url)
    assert await _recorded(db_session, *urls) == [True, True, False, False]


async def test_the_instance_wide_admission_is_limited_too(
    admin_browser_client: AsyncClient,
    auth_client: AsyncClient,
    db_session: AsyncSession,
    store: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid

    await _save_copy_mode(db_session)
    # A bucket of its own for this test: the instance-wide one is shared.
    real = route.RateLimiter
    bucket = f"test-{uuid.uuid4().hex}"
    monkeypatch.setattr(route, "RateLimiter", lambda prefix, limit, window: real(f"{prefix}-{bucket}", limit, window))
    monkeypatch.setattr(route, "all_new_urls_per_minute", lambda: 1)
    first, second = "https://other.example.net/first.png", "https://cdn.example.org/second.png"
    await _ask(admin_browser_client, first)
    await _ask(auth_client, second)
    assert await _recorded(db_session, first, second) == [True, False]


async def test_a_stored_copy_with_a_wrong_type_is_copied_again(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path
) -> None:
    await _save_copy_mode(db_session)
    key = copy_key(IMAGE)
    (store / key).write_bytes(PNG)
    db_session.add(ExternalImageCopy(key=key, url=IMAGE, status="ok", content_type="text/html", byte_size=len(PNG)))
    await db_session.commit()
    assert (await admin_browser_client.get(copy_src(IMAGE))).status_code == 404
    row = await _row(db_session)
    assert row is not None and row.status == "pending"


# --- review follow-ups ------------------------------------------------------


async def test_a_claim_taken_over_during_the_download_stores_nothing(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await _pending(db_session)
    real = copies.fetch_image

    async def taken_over(*args: object, **kwargs: object):
        # Another worker's dispatch moved the row on while this one downloaded.
        await db_session.execute(
            ExternalImageCopy.__table__.update()
            .where(ExternalImageCopy.key == key)
            .values(next_attempt_at=utcnow() + timedelta(minutes=9))
        )
        await db_session.commit()
        return await real(*args, transport=_serving(), resolver=_public)  # type: ignore[arg-type]

    monkeypatch.setattr(copies, "fetch_image", taken_over)
    assert await _try(db_session, key) is None
    assert not (store / key).exists()
    row = await _row(db_session)
    assert row is not None and row.status == "pending"


async def test_a_row_swept_during_the_download_stores_nothing(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await _pending(db_session)
    real = copies.fetch_image

    async def swept(*args: object, **kwargs: object):
        await db_session.execute(ExternalImageCopy.__table__.delete().where(ExternalImageCopy.key == key))
        await db_session.commit()
        return await real(*args, transport=_serving(), resolver=_public)  # type: ignore[arg-type]

    monkeypatch.setattr(copies, "fetch_image", swept)
    assert await _try(db_session, key) is None
    assert not (store / key).exists()


async def test_a_lost_file_after_a_late_success_starts_its_tries_over(
    admin_browser_client: AsyncClient, db_session: AsyncSession, store: Path
) -> None:
    await _save_copy_mode(db_session)
    key = copy_key(IMAGE)
    db_session.add(
        ExternalImageCopy(key=key, url=IMAGE, status="ok", content_type="image/png", attempts=copies.MAX_ATTEMPTS)
    )
    await db_session.commit()
    await admin_browser_client.get(copy_src(IMAGE))  # the file is gone: back to pending
    row = await _row(db_session)
    assert row is not None and row.status == "pending" and row.attempts == 0
    outcome = await _try(db_session, key, transport=_serving(), resolver=_public)
    assert outcome is not None and outcome.status == "ok"


async def test_waiting_for_quota_room_uses_up_no_tries(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    room = {"bytes": 0}
    monkeypatch.setattr(copies, "quota_bytes", lambda: room["bytes"])
    key = await _pending(db_session)
    for _day in range(copies.MAX_ATTEMPTS + 2):
        outcome = await _try(db_session, key, transport=_serving(), resolver=_public)
        assert outcome is not None and outcome.status == "over_quota"
        row = await _row(db_session)
        assert row is not None and row.next_attempt_at is not None
        assert row.next_attempt_at > utcnow() + timedelta(hours=23)  # the dispatcher looks again a day later
        row.next_attempt_at = utcnow()
        await db_session.commit()
    assert len(await _failures(db_session)) == 1  # audited when it started waiting, not every day
    # Room again, and the site has a bad moment: that is the first try, not the last.
    room["bytes"] = 10_000_000
    outcome = await _try(db_session, key, transport=_serving(code=503), resolver=_public)
    assert outcome is not None and outcome.status == "failed" and outcome.retry_in is not None


async def test_an_image_over_the_size_limit_is_not_called_over_quota(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(copies, "quota_bytes", lambda: 150)
    monkeypatch.setattr(copies, "max_image_bytes", lambda: 180)
    key = await _pending(db_session)
    outcome = await _try(db_session, key, transport=_serving(), resolver=_public)  # 208 bytes, declared
    assert outcome is not None and outcome.status == "too_large"


async def test_a_compressed_answer_fails_for_good(db_session: AsyncSession, store: Path) -> None:
    key = await _pending(db_session)
    gzipped = _serving(headers={"content-encoding": "gzip"})
    outcome = await _try(db_session, key, transport=gzipped, resolver=_public)
    assert outcome is not None and outcome.status == "compressed" and outcome.retry_in is None


async def test_the_sweep_counts_history_and_version_texts(db_session: AsyncSession, store: Path, issue: Issue) -> None:
    from specivo.models.journal import Journal, JournalDetail
    from tests.factories.version import VersionFactory

    urls = {
        "detail": "https://detail.example.org/a.png",
        "version": "https://version.example.org/a.png",
        "gone": "https://gone.example.org/a.png",
    }
    keys = {name: await _old_copy(db_session, store, url) for name, url in urls.items()}
    issue.description = "Edited: the chart is gone."
    journal = Journal(issue_id=issue.id, project_id=issue.project_id, user_id=issue.author_id, sequence=1)
    db_session.add(journal)
    await db_session.flush()
    db_session.add(
        JournalDetail(
            journal_id=journal.id,
            property="attr",
            prop_key="description",
            old_value=f"![chart]({urls['detail']})",
            new_value="Edited: the chart is gone.",
        )
    )
    db_session.add(VersionFactory.build(project_id=issue.project_id, description=f"![board]({urls['version']})"))
    await db_session.flush()

    assert await copies.sweep_unused_copies(db_session) == 1
    left = set((await db_session.scalars(select(ExternalImageCopy.key))).all())
    assert keys["detail"] in left and keys["version"] in left and keys["gone"] not in left


async def test_the_sweep_goes_on_past_one_batch(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(copies, "SWEEP_BATCH", 2)
    for n in range(5):
        await _old_copy(db_session, store, f"https://gone-{n}.example.org/a.png")
    assert await copies.sweep_unused_copies(db_session) == 5
    assert (await db_session.scalars(select(ExternalImageCopy))).all() == []


async def test_the_sweep_spares_a_copy_seen_after_it_was_read(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await _old_copy(db_session, store, "https://gone.example.org/a.png")
    real = copies._still_held

    async def seen_meanwhile(session: AsyncSession, needles: list[str]) -> set[str]:
        await session.execute(
            ExternalImageCopy.__table__.update().where(ExternalImageCopy.key == key).values(last_seen_at=utcnow())
        )
        return await real(session, needles)

    monkeypatch.setattr(copies, "_still_held", seen_meanwhile)
    assert await copies.sweep_unused_copies(db_session) == 0
    assert (store / key).exists()


async def test_a_failed_audit_write_does_not_undo_the_result(
    db_session: AsyncSession, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.security_audit_service import SecurityAuditService

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit table unavailable")

    monkeypatch.setattr(SecurityAuditService, "log_event", broken)
    key = await _pending(db_session, "http://10.1.2.3/a.png")
    outcome = await _try(db_session, key, transport=_serving(), resolver=_public)
    assert outcome is not None and outcome.status == "blocked_address"
    await db_session.commit()
    row = await _row(db_session, "http://10.1.2.3/a.png")
    assert row is not None and row.status == "blocked_address"
