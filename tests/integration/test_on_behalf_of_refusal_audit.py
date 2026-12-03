"""Refusals on behalf of a person: throttled audit rows, a flat 404, and web pages that refuse agent keys.

Driven through REST and the web pages, as the agents of the meetings world:

- **Throttle.** An agent whose person is deactivated and that keeps retrying
  writes one ``on_behalf_of_refused`` row a minute per actor, key and reason;
  the next row carries how many were left out (``details.suppressed``).
  Without Valkey every refusal is written, as with refused credentials.
- **Timing.** An agent's write on a meeting only its person may not open and
  one on a meeting that does not exist run the same queries before the
  response; the first one's audit row is written only after it.
- **Web pages.** A page requested with an agent's key is not signed in: it
  asks to sign in, never renders with the key's user, and sets no project
  limit or acting principal for the request, nor writes a refusal row.

Every audit read is scoped to the test's own actor: other workers write the
same events.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.audit_batch import AuditBatchMiddleware
from specivo.core.config import get_settings
from specivo.models.auth import ApiKey
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import acting_principal, api_key_scope, audit_throttle
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent, bind_audit_context, release_audit_context
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "Quarterly merger briefing"
#: ``agent`` takes part in the restricted meeting; ``member``, the person it works for, does not.
PARTICIPANTS = ("participant", "agent")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "OBT")
    clear_role_cache(db_session)
    return w


async def _refusals(db: AsyncSession, user: User) -> list[SecurityAuditLog]:
    stmt = (
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == user.id)
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars())


async def _deactivate(db: AsyncSession, world: World, name: str) -> None:
    world.user(name).status = "deactivated"
    await db.commit()


async def _restricted(client: AsyncClient, world: World) -> dict:
    people = [{"user_id": world.user(name).id} for name in PARTICIPANTS]
    return await create_meeting(client, world, title=SECRET, visibility="participants", participants=people)


# ---------------------------------------------------------------------------
# Throttle
# ---------------------------------------------------------------------------


async def test_a_hundred_retries_in_a_minute_write_one_row_and_the_next_row_counts_the_rest(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    agent = world.user("agent_for_author")
    await _deactivate(db_session, world, "author")

    for _ in range(100):
        resp = await call(client, world, "agent_for_author", "GET", world.base)
        assert resp.status_code == 403
        assert resp.json()["errors"][0]["code"] == "on_behalf_of_inactive"
    [first] = await _refusals(db_session, agent)
    key_id = await db_session.scalar(select(ApiKey.id).where(ApiKey.user_id == agent.id))
    assert first.details == {
        "reason": "on_behalf_of_inactive",
        "on_behalf_of": world.user("author").id,
        "api_key_id": key_id,
    }

    # The minute is over: the next refusal is written, with the 99 left out.
    await forget_audit_throttle()
    assert (await call(client, world, "agent_for_author", "GET", world.base)).status_code == 403
    rows = await _refusals(db_session, agent)
    assert len(rows) == 2
    # The 99 came from the same client address as the first.
    counted = dict(rows[1].details)
    first_at, last_at, claim = counted.pop("first_at"), counted.pop("last_at"), counted.pop("throttle_claim")
    assert first_at <= last_at and claim
    assert counted == {**first.details, "suppressed": 99, "ips": [first.ip_address]}
    assert rows[1].request_id and rows[1].ip_address

    # Another agent's refusals are throttled apart: its first one is written.
    await _deactivate(db_session, world, "member")
    assert (await call(client, world, "agent", "GET", world.base)).status_code == 403
    assert len(await _refusals(db_session, world.user("agent"))) == 1


async def test_without_valkey_every_refusal_is_written(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    async def unavailable() -> Any:
        raise ConnectionError("Valkey is down")

    await _deactivate(db_session, world, "author")
    with patch.object(audit_throttle, "get_redis", unavailable):
        for _ in range(3):
            assert (await call(client, world, "agent_for_author", "GET", world.base)).status_code == 403
    rows = await _refusals(db_session, world.user("agent_for_author"))
    assert len(rows) == 3
    assert all("suppressed" not in row.details for row in rows)


@pytest.mark.serial
async def test_a_refusal_outside_a_request_is_throttled_and_written_apart(
    db_session: AsyncSession, world: World
) -> None:
    """No request audit buffer (a task, a command): decided at once, written and committed in a session of its own.

    Serial: the rows are committed, and other workers' teardowns delete committed audit rows.
    """
    agent = world.user("agent")
    principal = acting_principal.ActingPrincipal(actor_id=agent.id, api_key_id=None, on_behalf_of_id=agent.works_for_id)
    for _ in range(5):
        await acting_principal.audit_refusal(
            db_session, agent, principal, "manage_meetings", world.project.id, acting_principal.CODE_NOT_PERMITTED
        )
    await forget_audit_throttle()
    await acting_principal.audit_refusal(
        db_session, agent, principal, "manage_meetings", world.project.id, acting_principal.CODE_NOT_PERMITTED
    )
    rows = await _refusals(db_session, agent)
    assert [row.details.get("suppressed") for row in rows] == [None, 4]
    assert {row.permission for row in rows} == {"manage_meetings"}
    assert {row.project_id for row in rows} == {world.project.id}


async def test_refusals_for_other_projects_or_permissions_are_not_folded_into_one_row(
    db_session: AsyncSession, world: World
) -> None:
    """Within one window, each project and permission an agent is refused for gets its own row."""
    agent = world.user("agent")
    principal = acting_principal.ActingPrincipal(actor_id=agent.id, api_key_id=None, on_behalf_of_id=agent.works_for_id)
    attempts = [
        ("manage_meetings", world.project.id),
        ("manage_meetings", world.project.id),
        ("manage_meetings", world.other.id),
        ("edit_issues", world.project.id),
        ("edit_issues", world.project.id),
    ]
    token = bind_audit_context([], hold_throttled=True)
    try:
        for permission, project_id in attempts:
            await acting_principal.audit_refusal(
                db_session, agent, principal, permission, project_id, acting_principal.CODE_NOT_PERMITTED
            )
    finally:
        held = release_audit_context(token)
    written = [admission.row for admission in await audit_throttle.admit_held(held)]
    assert [(e["permission"], e["project_id"]) for e in written] == [
        ("manage_meetings", world.project.id),
        ("manage_meetings", world.other.id),
        ("edit_issues", world.project.id),
    ]
    assert all(e["user_id"] == agent.id and "suppressed" not in e["details"] for e in written)

    # The next window of a key carries its own repeats only.
    await forget_audit_throttle()
    token = bind_audit_context([], hold_throttled=True)
    try:
        await acting_principal.audit_refusal(
            db_session, agent, principal, "edit_issues", world.project.id, acting_principal.CODE_NOT_PERMITTED
        )
    finally:
        held = release_audit_context(token)
    [again] = await audit_throttle.admit_held(held)
    assert again.row["details"]["suppressed"] == 1


async def test_a_valkey_that_does_not_answer_lets_the_row_through(monkeypatch: pytest.MonkeyPatch) -> None:
    class Hung:
        async def eval(self, *_args: Any) -> None:
            await asyncio.sleep(3600)

    async def hung() -> Hung:
        return Hung()

    monkeypatch.setattr(audit_throttle, "get_redis", hung)
    monkeypatch.setattr(audit_throttle, "VALKEY_TIMEOUT_SECONDS", 0.05)
    event = {"event_type": "on_behalf_of_refused", "details": {"n": 1}}
    admission = await audit_throttle.admit("on_behalf_of_refused:test:hung", event)
    assert admission is not None and admission.row == event and admission.mark is None


async def test_a_request_holds_a_bounded_number_of_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past :data:`audit_throttle.MAX_HELD` an event is decided and written at once, not held."""
    written: list[dict] = []

    async def write_apart(_session: Any, row: dict) -> None:
        written.append(row)

    monkeypatch.setattr(audit_throttle, "_write_apart", write_apart)
    token = bind_audit_context([], hold_throttled=True)
    try:
        for n in range(audit_throttle.MAX_HELD + 3):
            await audit_throttle.write(
                None,  # type: ignore[arg-type]
                f"cap-test:{n}",
                AuditEvent.ON_BEHALF_OF_REFUSED,
                user_id=None,
                details={"n": n},
            )
    finally:
        held = release_audit_context(token)
    assert len(held) == audit_throttle.MAX_HELD
    assert [fields["details"]["n"] for fields in written] == list(
        range(audit_throttle.MAX_HELD, audit_throttle.MAX_HELD + 3)
    )


async def test_a_request_that_fails_after_a_refusal_still_writes_its_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A held refusal is decided and written when the request ends in an unhandled error too."""
    flushed: list[list[dict]] = []

    async def flush(_self: AuditBatchMiddleware, events: list[dict], _app: object = None) -> bool:
        flushed.append(list(events))
        return True

    async def failing_app(_scope: Any, _receive: Any, _send: Any) -> None:
        await audit_throttle.write(
            None,  # type: ignore[arg-type]
            "fail-test:1",
            AuditEvent.ON_BEHALF_OF_REFUSED,
            user_id=None,
            details={"reason": "on_behalf_of_inactive"},
        )
        raise RuntimeError("boom")

    monkeypatch.setattr(AuditBatchMiddleware, "_flush_events", flush)
    scope = {"type": "http", "headers": [], "client": ("127.0.0.1", 50000)}
    with pytest.raises(RuntimeError, match="boom"):
        await AuditBatchMiddleware(failing_app)(scope, None, None)  # type: ignore[arg-type]
    [[row]] = flushed
    assert row["event_type"] == "on_behalf_of_refused" and row["details"] == {"reason": "on_behalf_of_inactive"}


async def test_a_task_that_outlives_its_request_writes_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the request is done, its context holds nothing more: a late event is decided and written at once."""
    written: list[dict] = []

    async def write_apart(_session: Any, row: dict) -> None:
        written.append(row)

    monkeypatch.setattr(audit_throttle, "_write_apart", write_apart)
    token = bind_audit_context([], hold_throttled=True)
    late = contextvars.copy_context()  # what a task started during the request carries
    assert release_audit_context(token) == []

    async def in_late_task() -> None:
        await audit_throttle.write(
            None,  # type: ignore[arg-type]
            "late-test:1",
            AuditEvent.ON_BEHALF_OF_REFUSED,
            user_id=None,
            details={"n": 1},
        )

    await asyncio.get_running_loop().create_task(in_late_task(), context=late)
    assert [fields["details"] for fields in written] == [{"n": 1}]


# ---------------------------------------------------------------------------
# Timing: a hidden meeting and a missing one
# ---------------------------------------------------------------------------


@contextmanager
def _statements_before_the_audit_flush(db: AsyncSession) -> Iterator[list[str]]:
    """The SQL run outside ``AuditBatchMiddleware``'s write of its buffer, which comes after the response."""
    statements: list[str] = []
    flushing = False
    flush = AuditBatchMiddleware._flush_events

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if not flushing:
            statements.append(re.sub(r"sa_savepoint_\d+", "sa_savepoint", statement))

    async def flush_and_mark(self: AuditBatchMiddleware, events: list[dict], app: object = None) -> bool:
        nonlocal flushing
        flushing = True
        try:
            return await flush(self, events, app)
        finally:
            flushing = False

    engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    try:
        with patch.object(AuditBatchMiddleware, "_flush_events", flush_and_mark):
            yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def test_a_write_on_a_hidden_meeting_runs_the_queries_of_one_on_a_missing_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    restricted = await _restricted(client, world)
    agent = world.user("agent")
    body = {"lock_version": restricted["lock_version"], "title": "Renamed"}
    hidden_url = f"{world.base}{restricted['number']}/"
    missing_url = f"{world.base}{restricted['number'] + 500}/"
    # Warm up the agent's session tracking and key bookkeeping, so both requests below start alike.
    assert (await call(client, world, "agent", "PATCH", missing_url, json=body)).status_code == 404

    runs: dict[str, list[str]] = {}
    for name, url in (("hidden", hidden_url), ("missing", missing_url)):
        await forget_audit_throttle()
        with _statements_before_the_audit_flush(db_session) as statements:
            resp = await call(client, world, "agent", "PATCH", url, json=body)
        assert resp.status_code == 404 and resp.json()["errors"][0]["code"] == "not_found"
        assert SECRET not in resp.text
        runs[name] = statements

    assert runs["hidden"] == runs["missing"]
    # The hidden one is still audited, after the response; the missing one is not.
    rows = await _refusals(db_session, agent)
    assert len(rows) == 1
    assert rows[0].details["reason"] == "on_behalf_of_not_permitted" and rows[0].permission == "manage_meetings"


# ---------------------------------------------------------------------------
# Web pages
# ---------------------------------------------------------------------------


@contextmanager
def _key_context_spies() -> Iterator[dict[str, int]]:
    calls = {"principal": 0, "scope": 0}
    activate, activate_scope = acting_principal.activate, api_key_scope.activate_api_key_scope

    def principal(*args: Any, **kwargs: Any) -> Any:
        calls["principal"] += 1
        return activate(*args, **kwargs)

    async def scope(*args: Any, **kwargs: Any) -> Any:
        calls["scope"] += 1
        return await activate_scope(*args, **kwargs)

    with (
        patch.object(acting_principal, "activate", principal),
        patch.object(api_key_scope, "activate_api_key_scope", scope),
    ):
        yield calls


@pytest.mark.parametrize("person_active", [True, False], ids=["person-active", "person-deactivated"])
async def test_a_web_page_requested_with_an_agent_key_is_not_rendered_with_its_context(
    client: AsyncClient, world: World, db_session: AsyncSession, person_active: bool
) -> None:
    if not person_active:
        await _deactivate(db_session, world, "author")
    page = f"/projects/{world.project.key}/"
    agent = world.user("agent_for_author")

    with _key_context_spies() as calls:
        resp = await call(client, world, "agent_for_author", "GET", page)
        # The same key on the REST API still resolves, so the spies do see a key when one is used.
        api = await call(client, world, "agent_for_author", "GET", world.base)
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("/login/")
    assert agent.display_name not in resp.text
    assert calls == {"principal": 1, "scope": 1}
    assert api.status_code == (200 if person_active else 403)
    assert acting_principal.current() is None
    # Only the REST call can have been refused on behalf of the person.
    assert len(await _refusals(db_session, agent)) == (0 if person_active else 1)


async def test_a_web_page_still_renders_for_a_browser_session(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    token = _make_access_token(world.user("author"), get_settings())
    resp = await client.get(f"/projects/{world.project.key}/", cookies={"access_token": token})
    assert resp.status_code == 200, resp.text
