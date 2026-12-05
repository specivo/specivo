"""The MCP tools ``specivo_log_ai_usage`` and ``specivo_ai_usage``.

The world of the REST tests (``test_ai_usage_api.build_world``). Every call
goes through the server's own tool entry point, so the key is authenticated,
its project limit bound and its agent session tracked as for a real client.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any

import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp import server
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.ai_usage import specivo_ai_usage, specivo_log_ai_usage
from specivo.models.agent_session import AgentSession
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.ai_usage_service import AiUsageInput, AiUsageService
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.untrusted import block_lines
from tests.integration.test_ai_usage_api import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]

DAY = "2026-03-10"


@pytest.fixture(autouse=True)
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every tool call on the test's rolled-back session."""

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    return await build_world(db_session, "mau")


def _as(w: World, name: str) -> None:
    mcp_raw_key_var.set(w.keys[name])


async def _log(w: World, who: str, **kw: Any) -> str:
    _as(w, who)
    values: dict[str, Any] = {
        "tool": "claude-code",
        "model": "lab-model-1",
        "provider": "testlab",
        "input_tokens": 1_000_000,
        "output_tokens": 100_000,
        "usage_date": DAY,
        "cost_type": "api",
    }
    values.update(kw)
    return await specivo_log_ai_usage(**values)


def _entry_id(text: str) -> int:
    return int(text.split("#", 1)[1].split()[0])


async def _refused(call: Any) -> str:
    with pytest.raises(ToolError) as exc:
        await call
    return str(exc.value)


async def _entry(db: AsyncSession, entry_id: int) -> AiUsageEntry:
    entry = await db.get(AiUsageEntry, entry_id)
    assert entry is not None
    await db.refresh(entry)
    return entry


async def test_descriptions_say_agents_cannot_count_their_tokens() -> None:
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in ("specivo_log_ai_usage", "specivo_ai_usage"):
        # The short listing keeps the rule; the full help explains it.
        assert "never estimate" in (tools[name].description or "").lower()
        assert "cannot see your own token counters" in (server.mcp.tool_help(name) or "")
        assert "/cost" in (server.mcp.tool_help(name) or "")
    assert "specivo_ai_usage_report" in tools


async def test_log_writes_an_mcp_entry(db_session: AsyncSession, w: World) -> None:
    text = await _log(w, "alice", issue_ref="MAUA-1", cache_read_tokens=500, comments="Login form")
    assert text.startswith("Logged AI usage entry #")
    assert "MAUA-1" in text and "API equivalent: 3" in text
    entry = await _entry(db_session, _entry_id(text))
    assert (entry.source, entry.user_id, entry.reporter_user_id) == ("mcp", w.users["alice"].id, w.users["alice"].id)
    assert entry.reporter_api_key_id == w.key_ids["alice"]
    assert (entry.issue_id, entry.attribution_method, entry.cache_read) == (w.public_issue.id, "explicit", 500)
    assert entry.comments == "Login form"
    events = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type == AuditEvent.AI_USAGE_LOGGED.value
                )
            )
        )
        .scalars()
        .all()
    )
    assert [e.details["entry_id"] for e in events] == [entry.id]
    assert events[0].details["source"] == "mcp"


async def test_log_an_unattended_subagent_run_of_a_profile(db_session: AsyncSession, w: World) -> None:
    text = await _log(
        w,
        "alice",
        issue_ref="MAUA-1",
        session_id="sess-child",
        parent_session_id="sess-root",
        unattended=True,
        profile="research",
    )
    entry = await _entry(db_session, _entry_id(text))
    assert (entry.parent_session_id, entry.unattended, entry.profile) == ("sess-root", True, "research")

    detail = await specivo_ai_usage(op="get", entry_id=entry.id)
    assert "Session: sess-child (parent sess-root)" in detail
    assert "Run: unattended (nobody in the loop)  Profile: research" in detail
    listed = await specivo_ai_usage(op="list", project_key="MAUA")
    assert "profile=research" in listed and "unattended" in listed

    plain = await _entry(db_session, _entry_id(await _log(w, "alice", issue_ref="MAUA-1")))
    assert (plain.parent_session_id, plain.unattended, plain.profile) == (None, False, None)
    assert "Run: attended" in await specivo_ai_usage(op="get", entry_id=plain.id)


async def test_log_falls_back_to_the_agent_sessions_issue(db_session: AsyncSession, w: World) -> None:
    # A first call opens the key's agent session; give it the issue the agent works on.
    unassigned = await _log(w, "alice")
    assert "unassigned" in unassigned
    agent_session = (
        await db_session.execute(select(AgentSession).where(AgentSession.api_key_id == w.key_ids["alice"]))
    ).scalar_one()
    agent_session.issue_id = w.public_issue.id
    await db_session.flush()

    text = await _log(w, "alice")
    assert "the issue this agent session works on" in text
    entry = await _entry(db_session, _entry_id(text))
    assert (entry.project_id, entry.issue_id, entry.attribution_method) == (
        w.a.id,
        w.public_issue.id,
        "mcp_session",
    )
    # Without log_ai_usage there, the session's issue is not used: the entry stays unassigned.
    dave_session = await _log(w, "dave")
    assert "unassigned" in dave_session
    dave = (
        await db_session.execute(select(AgentSession).where(AgentSession.api_key_id == w.key_ids["dave"]))
    ).scalar_one()
    dave.issue_id = w.public_issue.id
    await db_session.flush()
    assert "unassigned" in await _log(w, "dave")


async def test_log_with_a_cost_and_on_behalf(db_session: AsyncSession, w: World) -> None:
    text = await _log(w, "runner", project_key="MAUA", on_behalf_of="mau_bob", cost_amount="1.25", cost_currency="USD")
    assert "for mau_bob" in text
    entry = await _entry(db_session, _entry_id(text))
    assert (entry.user_id, entry.reporter_user_id) == (w.users["bob"].id, w.users["runner"].id)
    assert entry.reported_cost is not None and str(entry.reported_cost.amount) in ("1.25", "1.25000000")
    assert "Unknown" not in text

    assert "not an active member" in await _refused(_log(w, "runner", project_key="MAUA", on_behalf_of="mau_outsider"))
    assert "No user with the login" in await _refused(_log(w, "runner", project_key="MAUA", on_behalf_of="nobody"))
    assert "needs cost_currency" in await _refused(_log(w, "alice", cost_amount="1"))
    assert "is not in project" in await _refused(_log(w, "alice", project_key="MAUB", issue_ref="MAUA-1"))
    assert "denied" in await _refused(_log(w, "dave", project_key="MAUA"))


async def test_on_behalf_hides_which_logins_exist(w: World) -> None:
    for who, extra in (
        ("alice", {"project_key": "MAUA"}),
        ("alice", {"issue_ref": "MAUA-1"}),
        ("alice", {}),
        ("runner", {}),  # unassigned for someone else: administrators only
    ):
        answers = {
            await _refused(_log(w, who, on_behalf_of=login, **extra))
            for login in ("mau_bob", "mau_outsider", "mau_eve", "mau_admin", "nobody-here")
        }
        assert answers == {"You cannot log AI usage for this user here"}, (who, extra)


async def test_list_get_and_limited_keys(db_session: AsyncSession, w: World) -> None:
    project_entry = _entry_id(await _log(w, "alice", project_key="MAUA"))
    unassigned = _entry_id(await _log(w, "alice", tool="codex"))
    by_limited = _entry_id(await _log(w, "alice_limited"))
    bob_entry = _entry_id(await _log(w, "bob", project_key="MAUA"))
    mgr_b = _entry_id(await _log(w, "mgr", project_key="MAUB"))

    _as(w, "alice")
    mine = await specivo_ai_usage(op="list")
    assert "logged in your name (3 total" in mine
    for entry_id in (project_entry, unassigned, by_limited):
        assert f"#{entry_id} " in mine
    only_unassigned = await specivo_ai_usage(op="list", unassigned=True)
    assert f"#{project_entry} " not in only_unassigned and "(2 total" in only_unassigned
    assert "(1 total" in await specivo_ai_usage(op="list", tool="codex")
    in_project = await specivo_ai_usage(op="list", project_key="MAUA")
    assert f"#{project_entry} " in in_project and f"#{bob_entry} " not in in_project

    _as(w, "carol")
    everyone = await specivo_ai_usage(op="list", project_key="MAUA")
    assert f"#{project_entry} " in everyone and f"#{bob_entry} " in everyone
    only_bob = await specivo_ai_usage(op="list", project_key="MAUA", user_login="mau_bob")
    assert f"#{bob_entry} " in only_bob and f"#{project_entry} " not in only_bob
    assert "(0 total" in await specivo_ai_usage(op="list", project_key="MAUA", user_login="nobody")

    _as(w, "alice")
    detail = await specivo_ai_usage(op="get", entry_id=project_entry)
    assert f"AI usage entry #{project_entry}" in detail and "source mcp" in detail
    assert "not found" in await _refused(specivo_ai_usage(op="get", entry_id=bob_entry))

    # A project-limited key: unassigned entries only where it reported them, nothing outside its projects.
    _as(w, "alice_limited")
    limited = await specivo_ai_usage(op="list")
    assert f"#{by_limited} " in limited and f"#{unassigned} " not in limited
    _as(w, "mgr_limited")
    assert "not found" in (await _refused(specivo_ai_usage(op="get", entry_id=mgr_b))).lower()
    assert "not found" in (await _refused(specivo_ai_usage(op="list", project_key="MAUB"))).lower()
    assert "not found" in (await _refused(_log(w, "mgr_limited", project_key="MAUB"))).lower()


async def test_update_exclude_and_include(db_session: AsyncSession, w: World) -> None:
    entry_id = _entry_id(await _log(w, "alice"))
    _as(w, "alice")
    text = await specivo_ai_usage(
        op="update", entry_id=entry_id, issue_ref="MAUA-1", input_tokens=2_000_000, comments="Redone"
    )
    assert "MAUA-1" in text and "API equivalent: 5" in text and block_lines(text, "AI usage comments") == ["Redone"]
    entry = await _entry(db_session, entry_id)
    assert (entry.project_id, entry.input, entry.output, entry.revision) == (w.a.id, 2_000_000, 100_000, 2)

    text = await specivo_ai_usage(op="update", entry_id=entry_id, project_key="")
    assert "Where: unassigned" in text
    assert "at least one field" in await _refused(specivo_ai_usage(op="update", entry_id=entry_id))
    assert "needs entry_id" in await _refused(specivo_ai_usage(op="get"))
    assert "Invalid op" in await _refused(specivo_ai_usage(op="delete", entry_id=entry_id))

    _as(w, "carol")
    bob_entry = _entry_id(await _log(w, "bob", project_key="MAUA"))
    _as(w, "carol")
    assert "permission" in (await _refused(specivo_ai_usage(op="exclude", entry_id=bob_entry))).lower()
    _as(w, "mgr")
    assert "Excluded from reports" in await specivo_ai_usage(op="exclude", entry_id=bob_entry)
    assert "Excluded from reports" not in await specivo_ai_usage(op="include", entry_id=bob_entry)
    events = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog.event_type)).where(
                    SecurityAuditLog.event_type.in_(
                        [
                            AuditEvent.AI_USAGE_CHANGED.value,
                            AuditEvent.AI_USAGE_EXCLUDED.value,
                            AuditEvent.AI_USAGE_INCLUDED.value,
                        ]
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    assert sorted(events) == sorted(
        [AuditEvent.AI_USAGE_CHANGED.value] * 4
        + [AuditEvent.AI_USAGE_EXCLUDED.value, AuditEvent.AI_USAGE_INCLUDED.value]
    )


async def test_reporter_entries_keep_their_usage(db_session: AsyncSession, w: World) -> None:
    outcome = await AiUsageService().upsert(
        db_session,
        w.users["alice"],
        AiUsageInput(
            tool="claude-code",
            provider="testlab",
            model="lab-model-1",
            usage_date=date(2026, 3, 10),
            tokens={"input": 10, "output": 1},
            project_id=w.a.id,
            idempotency_key="mau-reporter-1",
        ),
        source="reporter",
    )
    await db_session.commit()
    entry_id = outcome.entry.id
    _as(w, "alice")
    assert "only the project, the issue, the comments and the billing can change" in await specivo_ai_usage(
        op="get", entry_id=entry_id
    )
    refused = await _refused(specivo_ai_usage(op="update", entry_id=entry_id, input_tokens=5))
    assert "only the project, the issue and the comments can change" in refused
    text = await specivo_ai_usage(op="update", entry_id=entry_id, issue_ref="MAUA-1", comments="Login")
    assert "MAUA-1" in text
    assert "Excluded from reports" in await specivo_ai_usage(op="exclude", entry_id=entry_id)


async def test_token_counts_include_the_long_context_bucket(db_session: AsyncSession, w: World) -> None:
    outcome = await AiUsageService().upsert(
        db_session,
        w.users["alice"],
        AiUsageInput(
            tool="claude-code",
            provider="testlab",
            model="lab-model-1",
            usage_date=date(2026, 3, 10),
            tokens={"input": 10, "output": 1},
            long_context={"input": 500, "cache_read": 70},
            project_id=w.a.id,
            idempotency_key="mau-reporter-long",
        ),
        source="reporter",
    )
    await db_session.commit()
    entry_id = outcome.entry.id
    _as(w, "alice")
    line = await specivo_ai_usage(op="list", project_key="MAUA")
    assert f"#{entry_id} " in line and "in=510 out=1 cache_read=70 (long_context=570)" in line
    detail = await specivo_ai_usage(op="get", entry_id=entry_id)
    assert "Tokens: in=510 out=1 cache_read=70 (long_context=570)" in detail
    assert "Long-context tokens (included above): input=500 cache_read=70" in detail


async def _reported(db: AsyncSession, user: Any, project_id: int | None, session_id: str, key: str) -> int:
    outcome = await AiUsageService().upsert(
        db,
        user,
        AiUsageInput(
            tool="claude-code",
            provider="testlab",
            model="lab-model-1",
            usage_date=date(2026, 3, 10),
            tokens={"input": 10, "output": 1},
            project_id=project_id,
            external_session_id=session_id,
            idempotency_key=key,
        ),
        source="reporter",
    )
    await db.commit()
    return outcome.entry.id


async def test_own_entries_show_and_filter_by_their_session(db_session: AsyncSession, w: World) -> None:
    alice, bob = w.users["alice"], w.users["bob"]
    in_project = await _reported(db_session, alice, w.a.id, "sess-one", "mau-sess-1")
    unassigned = await _reported(db_session, alice, None, "sess-one", "mau-sess-2")
    other_session = await _reported(db_session, alice, w.a.id, "sess-two", "mau-sess-3")
    bobs = await _reported(db_session, bob, w.a.id, "sess-one", "mau-sess-4")

    _as(w, "alice")
    mine = await specivo_ai_usage(op="list")
    assert "session=sess-one" in mine and "session=sess-two" in mine
    assert "Session: sess-one" in await specivo_ai_usage(op="get", entry_id=in_project)

    # One session's entries, in any project, and only the caller's own (Bob used the same id).
    session = await specivo_ai_usage(op="list", session_id="sess-one")
    assert "from session sess-one (2 total" in session
    assert f"#{in_project} " in session and f"#{unassigned} " in session
    assert f"#{other_session} " not in session and f"#{bobs} " not in session
    in_a = await specivo_ai_usage(op="list", project_key="MAUA", session_id="sess-one")
    assert f"#{in_project} " in in_a and f"#{unassigned} " not in in_a and f"#{bobs} " not in in_a

    # Someone else reading the project sees the entries, not their session ids, and cannot filter by them.
    _as(w, "carol")
    everyone = await specivo_ai_usage(op="list", project_key="MAUA")
    assert f"#{in_project} " in everyone and "session=" not in everyone
    assert "Session:" not in await specivo_ai_usage(op="get", entry_id=in_project)
    assert "(0 total" in await specivo_ai_usage(op="list", project_key="MAUA", session_id="sess-one")


# ---------------------------------------------------------------------------
# Idempotency key, started_at and ended_at
# ---------------------------------------------------------------------------


async def _entries_with_key(db: AsyncSession, key: str) -> list[AiUsageEntry]:
    rows = await db.execute(select(AiUsageEntry).where(AiUsageEntry.idempotency_key == key))
    return list(rows.scalars().all())


async def test_same_key_twice_records_one_entry(db_session: AsyncSession, w: World) -> None:
    first = await _log(w, "alice", issue_ref="MAUA-1", idempotency_key="mau-run-1")
    assert first.rstrip().endswith("(created)")
    again = await _log(w, "alice", issue_ref="MAUA-1", idempotency_key="mau-run-1")
    assert again.rstrip().endswith("(unchanged)")
    assert _entry_id(again) == _entry_id(first)
    entries = await _entries_with_key(db_session, "mau-run-1")
    assert len(entries) == 1
    entry = await _entry(db_session, entries[0].id)
    assert (entry.revision, entry.source, entry.is_locked) == (1, "mcp", False)

    events = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type == AuditEvent.AI_USAGE_LOGGED.value
                )
            )
        )
        .scalars()
        .all()
    )
    assert sorted(e.details["upsert"] for e in events) == ["created", "unchanged"]
    assert all("mau-run-1" not in str(e.details) for e in events)


async def test_same_key_with_new_totals_replaces_them(db_session: AsyncSession, w: World) -> None:
    first = await _log(w, "alice", idempotency_key="mau-run-2", comments="First try")
    text = await _log(w, "alice", idempotency_key="mau-run-2", input_tokens=2_000_000, comments="Ignored")
    assert text.rstrip().endswith("(updated, revision 2)")
    assert _entry_id(text) == _entry_id(first)
    assert "API equivalent: 5" in text
    entry = await _entry(db_session, _entry_id(text))
    assert (entry.input, entry.revision) == (2_000_000, 2)
    assert entry.comments == "First try"  # a replay never touches the comments
    assert len(await _entries_with_key(db_session, "mau-run-2")) == 1

    # Still editable by its person: MCP entries with a key are not locked.
    _as(w, "alice")
    await specivo_ai_usage(op="update", entry_id=entry.id, input_tokens=3_000_000)
    entry = await _entry(db_session, entry.id)
    assert (entry.input, entry.revision) == (3_000_000, 3)


async def test_started_at_with_an_offset_is_stored_in_utc(db_session: AsyncSession, w: World) -> None:
    text = await _log(
        w,
        "alice",
        usage_date=None,
        idempotency_key="mau-run-3",
        started_at="2026-03-10T09:15:00+07:00",
        ended_at="2026-03-10T10:45:00+07:00",
    )
    entry = await _entry(db_session, _entry_id(text))
    assert entry.started_at == datetime(2026, 3, 10, 2, 15, tzinfo=UTC)
    assert entry.ended_at == datetime(2026, 3, 10, 3, 45, tzinfo=UTC)
    assert entry.usage_date == date(2026, 3, 10)
    assert entry.priced_at == entry.started_at

    # 06:30 in Bangkok on 11 March is still 10 March in UTC.
    early = await _log(w, "alice", usage_date=None, started_at="2026-03-11T06:30:00+07:00")
    assert (await _entry(db_session, _entry_id(early))).usage_date == date(2026, 3, 10)


async def test_started_at_and_ended_at_are_validated(w: World) -> None:
    assert "time zone offset" in await _refused(_log(w, "alice", started_at="2026-03-10T09:15:00"))
    assert "started_at" in await _refused(_log(w, "alice", started_at="not a time"))
    assert "started_at must fall on usage_date" in await _refused(
        _log(w, "alice", usage_date="2026-03-11", started_at="2026-03-10T09:15:00Z")
    )
    assert "ended_at must not be before started_at" in await _refused(
        _log(w, "alice", started_at="2026-03-10T09:15:00Z", ended_at="2026-03-10T09:00:00Z")
    )
    assert "ended_at must fall on usage_date" in await _refused(_log(w, "alice", ended_at="2026-03-11T00:00:01Z"))
    assert "idempotency_key" in await _refused(_log(w, "alice", idempotency_key="has a space"))
    assert "idempotency_key" in await _refused(_log(w, "alice", idempotency_key="k" * 129))


async def test_key_of_another_reporter_is_refused(db_session: AsyncSession, w: World) -> None:
    await _log(w, "runner", project_key="MAUA", on_behalf_of="mau_alice", idempotency_key="mau-run-4")
    refused = await _refused(_log(w, "alice", project_key="MAUA", idempotency_key="mau-run-4"))
    assert "another account reported" in refused
    # The same key in another user's name is another bucket.
    assert (await _log(w, "bob", project_key="MAUA", idempotency_key="mau-run-4")).rstrip().endswith("(created)")
    assert len(await _entries_with_key(db_session, "mau-run-4")) == 2


async def test_replay_naming_another_project_is_refused(w: World) -> None:
    await _log(w, "mgr", issue_ref="MAUA-1", idempotency_key="mau-run-5")
    refused = await _refused(_log(w, "mgr", project_key="MAUB", idempotency_key="mau-run-5"))
    assert "belongs to another project" in refused


async def test_update_sets_and_clears_a_billing_override(db_session: AsyncSession, w: World) -> None:
    from specivo.services.ai_billing_account_service import AiBillingAccountService, BillingAccountInput

    accounts = AiBillingAccountService()
    gateway = await accounts.create(
        db_session,
        BillingAccountInput(slug="mau-gw", name="Corp gateway", kind="gateway", payer="employer"),
        owner=None,
        actor=w.users["admin"],
    )
    own = await accounts.create(
        db_session,
        BillingAccountInput(slug="mau-key", name="Own key", kind="api_key", payer="employee"),
        owner=w.users["alice"],
        actor=w.users["admin"],
    )
    await db_session.commit()
    entry_id = _entry_id(await _log(w, "alice", issue_ref="MAUA-1"))
    _as(w, "alice")

    text = await specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-gw")
    assert "Payer: employer  Billing account: mau-gw  (set by hand; clear it with billing_account='')" in text
    entry = await _entry(db_session, entry_id)
    assert (entry.billing_method, entry.billing_account_id, entry.payer) == ("manual", gateway.id, "employer")

    await specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-key")
    assert (await _entry(db_session, entry_id)).billing_account_id == own.id

    text = await specivo_ai_usage(op="update", entry_id=entry_id, payer="employee")
    assert "Payer: employee  (set by hand" in text
    assert (await _entry(db_session, entry_id)).billing_account_id is None

    text = await specivo_ai_usage(op="update", entry_id=entry_id, billing_account="")
    assert "(resolved: none)" in text and "Payer: unknown" in text
    assert (await _entry(db_session, entry_id)).billing_method == "none"

    refused = await _refused(specivo_ai_usage(op="update", entry_id=entry_id, billing_account="nope"))
    assert "Choose an active billing account" in refused

    changed = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type == AuditEvent.AI_USAGE_CHANGED.value
                )
            )
        )
        .scalars()
        .all()
    )
    assert [e.details["fields"] for e in changed] == [["billing"]] * 4
    overridden = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog))
                .where(SecurityAuditLog.event_type == AuditEvent.AI_USAGE_BILLING_OVERRIDDEN.value)
                .order_by(SecurityAuditLog.id)
            )
        )
        .scalars()
        .all()
    )
    assert [e.details["override"] for e in overridden] == ["set", "set", "set", "cleared"]


async def test_a_reader_who_may_not_edit_learns_nothing_about_account_slugs(db_session: AsyncSession, w: World) -> None:
    """carol reads bob's entry but may not edit it: a slug of bob's and an unknown one get the same refusal.

    The slug is looked up among the entry user's own accounts, so before the edit check it would tell
    carol which personal accounts bob holds.
    """
    from specivo.services.ai_billing_account_service import AiBillingAccountService, BillingAccountInput

    await AiBillingAccountService().create(
        db_session,
        BillingAccountInput(slug="mau-bob-key", name="Bob key", kind="api_key", payer="employee"),
        owner=w.users["bob"],
        actor=w.users["admin"],
    )
    await db_session.commit()
    entry_id = _entry_id(await _log(w, "bob", project_key="MAUA"))
    _as(w, "carol")
    known = await _refused(specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-bob-key"))
    unknown = await _refused(specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-nope"))
    assert known == unknown
    assert "permission" in known.lower()
    assert (await _entry(db_session, entry_id)).billing_method != "manual"


async def test_an_editor_gets_422_for_an_unknown_slug_and_sets_a_known_one(db_session: AsyncSession, w: World) -> None:
    from specivo.services.ai_billing_account_service import AiBillingAccountService, BillingAccountInput

    own = await AiBillingAccountService().create(
        db_session,
        BillingAccountInput(slug="mau-bob-key", name="Bob key", kind="api_key", payer="employee"),
        owner=w.users["bob"],
        actor=w.users["admin"],
    )
    await db_session.commit()
    entry_id = _entry_id(await _log(w, "bob", project_key="MAUA"))
    _as(w, "bob")
    refused = await _refused(specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-nope"))
    assert "Choose an active billing account" in refused
    text = await specivo_ai_usage(op="update", entry_id=entry_id, billing_account="MAU-BOB-KEY")
    assert "Billing account: mau-bob-key" in text
    entry = await _entry(db_session, entry_id)
    assert (entry.billing_method, entry.billing_account_id) == ("manual", own.id)


async def test_a_manager_cannot_name_a_persons_private_account(db_session: AsyncSession, w: World) -> None:
    from specivo.services.ai_billing_account_service import AiBillingAccountService, BillingAccountInput

    await AiBillingAccountService().create(
        db_session,
        BillingAccountInput(slug="mau-key2", name="Own key", kind="api_key", payer="employee"),
        owner=w.users["alice"],
        actor=w.users["admin"],
    )
    await db_session.commit()
    entry_id = _entry_id(await _log(w, "alice", issue_ref="MAUA-1"))
    _as(w, "mgr")
    refused = await _refused(specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-key2"))
    assert "Choose an active billing account" in refused
    text = await specivo_ai_usage(op="update", entry_id=entry_id, payer="employee")
    assert "Payer: employee" in text


async def test_a_personal_account_does_not_hide_an_instance_account_of_the_same_slug(
    db_session: AsyncSession, w: World
) -> None:
    """The manager cannot see alice's own ``mau-shared`` and gets the instance one; alice gets her own."""
    from specivo.services.ai_billing_account_service import AiBillingAccountService, BillingAccountInput

    accounts = AiBillingAccountService()
    shared = await accounts.create(
        db_session,
        BillingAccountInput(slug="mau-shared", name="Corp gateway", kind="gateway", payer="employer"),
        owner=None,
        actor=w.users["admin"],
    )
    own = await accounts.create(
        db_session,
        BillingAccountInput(slug="mau-shared", name="Own key", kind="api_key", payer="employee"),
        owner=w.users["alice"],
        actor=w.users["admin"],
    )
    await db_session.commit()
    entry_id = _entry_id(await _log(w, "alice", issue_ref="MAUA-1"))
    _as(w, "mgr")
    await specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-shared")
    assert (await _entry(db_session, entry_id)).billing_account_id == shared.id
    _as(w, "alice")
    await specivo_ai_usage(op="update", entry_id=entry_id, billing_account="mau-shared")
    assert (await _entry(db_session, entry_id)).billing_account_id == own.id
