"""Project deletion cuts off reads before a worker incrementally removes the data."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.conversations import api as conversations
from specivo.core.delete_batches import Cascade
from specivo.core.exceptions import NotFoundError
from specivo.core.utils import utcnow
from specivo.mcp.tools.wiki import _read_wiki
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.attachment import Attachment
from specivo.models.inbound_mail import InboundMessage
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project, ProjectKeyRefreshRequest
from specivo.models.relation import IssueRelation
from specivo.models.repository import RepositoryIntegration
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.time_entry import TimeEntryActivity
from specivo.models.user import User
from specivo.models.webhook import Webhook
from specivo.schemas.project import ProjectCreate
from specivo.services import project_purge
from specivo.services.ai_spend_report_service import AiSpendReportService, ReportFilters
from specivo.services.ai_usage_rollup import rollup_reads
from specivo.services.ai_usage_service import AiUsageService
from specivo.services.project_service import ProjectService
from specivo.services.wiki_service import WikiService
from specivo.testing.factories.issue import IssueFactory
from specivo.testing.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from specivo.testing.factories.meeting import add_meeting
from specivo.testing.factories.notification import NotificationFactory
from specivo.testing.factories.project import ProjectFactory
from specivo.testing.factories.time_entry import TimeEntryActivityFactory, TimeEntryFactory
from specivo.testing.factories.user import TEST_PASSWORD, UserFactory
from tests.integration.no_ai_guard import (
    AiCallGuard,
    fail_on_ai_call,  # noqa: F401
)
from tests.integration.project_purge_helpers import clean_conversations, wait_on_lock
from tests.sql_plans import recorded

pytestmark = pytest.mark.integration

_CASCADE = text("""
WITH RECURSIVE descendants(relation) AS (
    SELECT to_regclass(:root)::oid
    UNION
    SELECT fk.conrelid FROM pg_constraint fk JOIN descendants d ON d.relation = fk.confrelid
    WHERE fk.contype = 'f' AND fk.confdeltype = 'c' AND fk.conparentid = 0
)
SELECT c.relname FROM descendants d JOIN pg_class c ON c.oid = d.relation
""")


async def test_schema_projects_and_conversations_have_a_batch_for_each_cascading_table(
    db_session: AsyncSession,
) -> None:
    core = await project_purge.core_plan(db_session)
    assert set(core.order) == set(await db_session.scalars(_CASCADE, {"root": "public.projects"}))
    assert [(fk.child, fk.columns) for fk in core.self_cascades()] == [("issues", ("root_id",))]
    assert [(fk.child, fk.parent, fk.columns) for fk in core.blocking_foreign_keys()] == [
        ("projects", "projects", ("parent_id",))
    ]

    conv = await conversations.project_purge_batches(db_session)
    cascade = set(await db_session.scalars(_CASCADE, {"root": "conv.conversations"}))
    scoped = set(
        await db_session.scalars(
            text("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'project_id' AND NOT a.attisdropped
        WHERE n.nspname = 'conv' AND c.relkind IN ('r', 'p') AND NOT c.relispartition
    """)
        )
    )
    assert cascade | scoped <= {batch.table for batch in conv if not batch.clear}
    for path in (fk for paths in core.paths.values() for fk in paths):
        assert core.order.index(path.child) < core.order.index(path.parent)


async def test_hidden_and_key_reserved_until_purge(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, realtime_recorder
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    data = {"key": "PURGETEST", "identifier": "purge-test", "name": "Purge visibility sample", "is_public": True}
    created = await admin_client.post("/api/v1/projects/", json=data)
    assert created.status_code == 201
    project_id = created.json()["id"]

    async def get_project():
        return await admin_client.get(f"/api/v1/projects/{data['key']}/")

    assert (await get_project()).status_code == 200
    assert (await admin_client.delete(f"/api/v1/projects/{data['key']}/")).status_code == 204
    assert (await get_project()).status_code == 404
    assert any(
        item.type == "control.access_changed" and item.payload.get("project_id") == project_id
        for item in realtime_recorder.flush()
    )
    assert (await db_session.get_one(Project, project_id, populate_existing=True)).deleting_at is not None

    listing = await admin_client.get("/api/v1/projects/", params={"q": data["key"]})
    assert listing.json()["total_count"] == 0
    assert (await admin_client.post("/api/v1/projects/", json=data)).status_code == 409


async def test_request_disables_repository_and_webhook_deliveries(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    target = ProjectFactory.build()
    neighbour = ProjectFactory.build()
    db_session.add_all((target, neighbour))
    await db_session.flush()
    integrations = [
        RepositoryIntegration(
            project_id=p.id,
            provider="github",
            repo_full_name="demo/operations",
            repo_url="https://forge.example/demo/operations",
            secret_encrypted="unused",
        )
        for p in (target, neighbour)
    ]
    hooks = [Webhook(project_id=p.id, url="https://hooks.example/events", secret="unused") for p in (target, neighbour)]
    db_session.add_all([*integrations, *hooks])
    await db_session.commit()

    assert (await admin_client.delete(f"/api/v1/projects/{target.key}/")).status_code == 204

    for pending, untouched in (integrations, hooks):
        await db_session.refresh(pending)
        await db_session.refresh(untouched)
        assert not pending.is_active
        assert untouched.is_active


async def test_usage_without_an_issue_disappears_from_cross_project_reads(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    reader = UserFactory.build()
    author = UserFactory.build()
    target = ProjectFactory.build()
    db_session.add_all((reader, author, target))
    await db_session.flush()
    role = Role(name="Purge usage reader", permissions=["view_ai_usage"], builtin=0, ai_usage_visibility="all")
    member = Member(project_id=target.id, user_id=reader.id)
    db_session.add_all((role, member))
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    day = utcnow().date()
    entries = [
        AiUsageEntry(
            user_id=owner.id,
            reporter_user_id=owner.id,
            project_id=project_id,
            tool_slug="codex",
            provider="testlab",
            model="demo",
            usage_date=day,
            priced_at=utcnow(),
            input=23,
            source="manual",
            attribution_method="explicit",
        )
        for owner, project_id in ((reader, target.id), (author, target.id), (reader, None))
    ]
    db_session.add_all(entries)
    await db_session.commit()
    assert await _usage_counts(db_session, reader, admin_client.state.user, day) == (3, 3, 3)

    await project_purge.request_purge(db_session, target, admin_client.state.user, None)
    await db_session.commit()

    assert await _usage_counts(db_session, reader, admin_client.state.user, day) == (1, 1, 1)
    assert await db_session.scalar(select(AiUsageEntry.id).where(AiUsageEntry.id == entries[0].id)) == entries[0].id


async def test_admin_spend_keeps_its_rollup_after_the_purge_removes_modules(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    actor = admin_client.state.user
    target, neighbour = ProjectFactory.build(), ProjectFactory.build()
    db_session.add_all((target, neighbour))
    await db_session.flush()
    day = utcnow().date()
    for project in (target, neighbour):
        issue = await _add_issue(db_session, project, actor)
        db_session.add(_usage_entry(project, actor, issue.id))
    await db_session.flush()

    await project_purge.request_purge(db_session, target, actor, None)
    await db_session.commit()
    with rollup_reads(True), recorded(db_session, "ai_usage_daily") as statements:
        report = await AiSpendReportService().report(
            db_session,
            actor,
            project=None,
            date_from=day,
            date_to=day,
            filters=ReportFilters(provider="purge-test"),
            include_seat_cost=False,
            with_agent_time=False,
        )
    assert report.totals.entries == 1
    assert statements


async def _issue_lookups(session: AsyncSession) -> dict[str, int]:
    """A tracker, status and priority of this test's own."""
    status, priority = StatusFactory.build(), PriorityFactory.build()
    session.add_all((status, priority))
    await session.flush()
    tracker = TrackerFactory.build(default_status_id=status.id)
    session.add(tracker)
    await session.flush()
    return {"tracker_id": tracker.id, "status_id": status.id, "priority_id": priority.id}


async def _add_issue(session: AsyncSession, project: Project, actor: User) -> Issue:
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        author_id=actor.id,
        sequence_number=1,
        **await _issue_lookups(session),
    )
    session.add(issue)
    await session.flush()
    return issue


def _usage_entry(project: Project, actor: User, issue_id: int) -> AiUsageEntry:
    return AiUsageEntry(
        user_id=actor.id,
        reporter_user_id=actor.id,
        project_id=project.id,
        issue_id=issue_id,
        tool_slug="codex",
        provider="purge-test",
        model="demo",
        usage_date=utcnow().date(),
        priced_at=utcnow(),
        input=23,
        source="manual",
        attribution_method="explicit",
    )


async def _usage_counts(session: AsyncSession, reader: User, admin: User, day: date) -> tuple[int, int, int]:
    usage = AiUsageService()
    _, person_count = await usage.list_entries(session, reader, provider="testlab", date_from=day, date_to=day)
    _, admin_count = await usage.list_entries(session, admin, provider="testlab", date_from=day, date_to=day)
    report = await AiSpendReportService().report(
        session,
        admin,
        project=None,
        date_from=day,
        date_to=day,
        filters=ReportFilters(provider="testlab"),
        include_seat_cost=False,
        with_agent_time=False,
    )
    return person_count, admin_count, report.totals.entries


async def _reader_token(client: AsyncClient, session: AsyncSession, project_id: int | None, name: str) -> str:
    user = UserFactory.build(login=f"purge_reader_{name}")
    session.add(user)
    await session.flush()
    if project_id is not None:
        role = Role(name=f"Purge reader {name}", permissions=["view_issues", "view_wiki"], builtin=0)
        member = Member(project_id=project_id, user_id=user.id)
        session.add_all((role, member))
        await session.flush()
        session.add(MemberRole(member_id=member.id, role_id=role.id))
    await session.commit()
    response = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert response.status_code == 200
    return response.json()["access_token"]


async def test_hidden_from_readers_and_keyword_search_before_worker_runs(
    admin_client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    fail_on_ai_call: AiCallGuard,  # noqa: F811
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    data = {"key": "PURSEARCH", "identifier": "purge-search", "name": "Searchable purge", "is_public": True}
    created = await admin_client.post("/api/v1/projects/", json=data)
    target_id = created.json()["id"]
    other = ProjectFactory.build(key="PURNEIGH", identifier="purge-neighbour-search")
    subject = "Lighthouse rehearsal"
    issue = IssueFactory.build(
        project_id=target_id,
        project_key=data["key"],
        author_id=admin_client.state.user.id,
        sequence_number=17,
        subject=subject,
        **await _issue_lookups(db_session),
    )
    db_session.add_all((other, issue))
    page, _ = await WikiService().create_page(
        db_session, target_id, "Lighthouse procedure", "Procedure for the watch", admin_client.state.user
    )
    wiki_url = f"/api/v1/projects/{data['key']}/wiki/{page.slug}/"
    await db_session.commit()
    tokens = [
        await _reader_token(admin_client, db_session, target_id, "member"),
        await _reader_token(admin_client, db_session, None, "outside"),
        await _reader_token(admin_client, db_session, other.id, "neighbour"),
        admin_client.state.token,
    ]
    url = f"/api/v1/projects/{data['key']}/"
    params = {"q": issue.display_key, "mode": "keyword"}
    before = await admin_client.get("/api/v1/search/", params=params)
    assert subject in before.text
    assert (await admin_client.get(wiki_url)).status_code == 200
    assert page.title in await _read_wiki(db_session, admin_client.state.user, data["key"], page.slug)
    assert (await admin_client.delete(url)).status_code == 204

    async with AsyncSession(await db_session.connection()) as mcp_session:
        with pytest.raises(NotFoundError):
            await _read_wiki(mcp_session, admin_client.state.user, data["key"], page.slug)
    for token in tokens:
        headers = {"Authorization": f"Bearer {token}"}
        assert (await admin_client.get(url, headers=headers)).status_code == 404
        assert (await admin_client.get(wiki_url, headers=headers)).status_code == 404
        assert (await admin_client.get(f"/api/v1/issues/{issue.display_key}/", headers=headers)).status_code == 404
        search = await admin_client.get("/api/v1/search/", params=params, headers=headers)
        assert search.status_code == 200
        assert subject not in search.text and search.json()["total_count"] == 0
        projects = await admin_client.get("/api/v1/projects/", params={"q": data["key"]}, headers=headers)
        assert projects.json()["total_count"] == 0
    assert not fail_on_ai_call.calls


_SEED_ISSUES = text("""
    INSERT INTO issues
       (project_id, project_key, sequence_number, subject, tracker_id, status_id, priority_id, author_id, lock_version)
    SELECT :project, :key, seq, 'Purge workload', :tracker_id, :status_id, :priority_id, :actor, 0
    FROM generate_series(1, :size) AS seq
""")

_SEED_JOURNALS = text("""
    WITH inserted AS (
        INSERT INTO journals (issue_id, project_id, user_id, notes, sequence)
        SELECT id, project_id, author_id, 'Purge workload note', 1 FROM issues WHERE project_id = :project
        RETURNING id
    )
    INSERT INTO journal_details (journal_id, property, prop_key, new_value)
    SELECT id, 'attr', 'subject', 'Purge example' FROM inserted
""")


async def _seed(session: AsyncSession) -> tuple[Project, Project, User, dict[str, int]]:
    key = uuid4().hex[:8].upper()
    target = ProjectFactory.build(key=f"PB{key}", identifier=f"purge-batch-{key.lower()}")
    neighbour = ProjectFactory.build(key=f"PN{key}", identifier=f"purge-neighbour-{key.lower()}")
    actor = UserFactory.build()
    session.add_all((target, neighbour, actor))
    await session.flush()
    lookups = await _issue_lookups(session)
    for project, size in ((target, 20000), (neighbour, 3)):
        await session.execute(
            _SEED_ISSUES, {"project": project.id, "key": project.key, "actor": actor.id, "size": size} | lookups
        )
        await session.execute(_SEED_JOURNALS, {"project": project.id})
    return target, neighbour, actor, lookups


async def _seed_neighbour(session: AsyncSession, project: Project, actor: User, activity_id: int) -> int:
    issue_ids = list(await session.scalars(select(Issue.id).where(Issue.project_id == project.id).order_by(Issue.id)))
    first, second = issue_ids[:2]
    await WikiService().create_page(session, project.id, "Neighbour procedures", "Retain this page", actor)
    attachment = Attachment(
        container_type="Issue",
        container_id=first,
        filename="instructions.txt",
        disk_filename=f"{uuid4().hex}.txt",
        author_id=actor.id,
    )
    session.add_all(
        [
            attachment,
            TimeEntryFactory.build(project_id=project.id, issue_id=first, user_id=actor.id, activity_id=activity_id),
            IssueRelation(issue_from_id=first, issue_to_id=second, relation_type="relates"),
            NotificationFactory.build(project_id=project.id, issue_id=first, user_id=actor.id),
            _usage_entry(project, actor, first),
        ]
    )
    await add_meeting(session, project_id=project.id, author_id=actor.id)
    return attachment.id


async def _children(session: AsyncSession, project: Project) -> tuple[int, int, int]:
    return tuple(
        (
            await session.execute(
                text("""
        SELECT (SELECT count(*) FROM issues WHERE project_id = :project),
               (SELECT count(*) FROM journals WHERE project_id = :project),
               (SELECT count(*) FROM journal_details d JOIN journals j ON j.id = d.journal_id
                     WHERE j.project_id = :project)
    """),
                {"project": project.id},
            )
        ).one()
    )


async def _cascade_counts(session: AsyncSession, project_id: int) -> dict[str, int]:
    core = await project_purge.core_plan(session)
    conv = await Cascade.load(session, "conv", "conversations", "project_id")
    scoped = {
        ("conv", batch.table): "r.project_id = :project_id"
        for batch in await conversations.project_purge_batches(session)
        if batch.table not in conv.paths and not batch.clear
    }
    for plan in (core, conv):
        scoped.update({(plan.schema, table): plan.predicate(table) for table in plan.order})
    return {
        f"{schema}.{table}": int(
            await session.scalar(
                text(f'SELECT count(*) FROM "{schema}"."{table}" AS r WHERE {predicate}'),
                {"project_id": project_id},
            )
            or 0
        )
        for (schema, table), predicate in scoped.items()
    }


# Serial: its rows are committed, and the parallel workers share the database.
@pytest.mark.serial
async def test_purge_commits_batches_and_resumes_after_interruption(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    target = neighbour = actor = None
    lookups: dict[str, int] = {}
    activity = TimeEntryActivityFactory.build()
    mail_id = attachment_id = None
    transactions: list[int] = []
    writes: Counter[str] = Counter()

    def record(_conn, cursor, statement, _params, _context, _executemany):
        if statement.startswith("WITH picked AS") and " DELETE FROM " in statement:
            writes[statement.split(" DELETE FROM ")[1].split(" AS r")[0]] += max(cursor.rowcount, 0)
            transactions[-1] += max(cursor.rowcount, 0)
        elif statement.startswith("DELETE FROM issues "):
            transactions[-1] += max(cursor.rowcount, 0)

    def start(_conn):
        transactions.append(0)

    def stopped() -> bool:
        return writes['"public"."journal_details"'] >= project_purge.BATCH_SIZE

    try:
        async with factory.begin() as session:
            target, neighbour, actor, lookups = await _seed(session)
            session.add(activity)
            await session.flush()
            await conversations.create(session, kind="chat", project_id=neighbour.id, access="members")
            attachment_id = await _seed_neighbour(session, neighbour, actor, activity.id)
            issue_id = await session.scalar(select(Issue.id).where(Issue.project_id == target.id).limit(1))
            mail = InboundMessage(
                project_id=target.id,
                issue_id=issue_id,
                message_id_hash=uuid4().hex,
                raw_sha256="0" * 64,
                raw_size=0,
            )
            link = MirroredIssue(
                project_id=target.id,
                issue_id=issue_id,
                host="forge.example",
                provider="github",
                external_id="1001",
                external_number=1,
                repo_full_name="demo/operations",
            )
            session.add_all((mail, link))
            await session.flush()
            mail_id, link_id = mail.id, link.id
            neighbour_counts = await _cascade_counts(session, neighbour.id)
            for table in (
                "wiki_pages",
                "time_entries",
                "issue_relations",
                "notifications",
                "ai_usage_entries",
                "meetings",
            ):
                assert neighbour_counts.get(f"public.{table}", 0) > 0
        async with factory.begin() as session:
            project = await session.get_one(Project, target.id)
            await project_purge.request_purge(session, project, actor, None)
        event.listen(db_engine.sync_engine, "begin", start)
        event.listen(db_engine.sync_engine, "after_cursor_execute", record)
        monkeypatch.setattr(project_purge, "soft_limit_reached", stopped)

        await project_purge.ProjectPurger(factory, target.id, project_purge.BATCH_SIZE).run()
        async with factory() as session:
            assert await _children(session, target) == (20000, 20000, 18000)
            assert await _children(session, neighbour) == (3, 3, 3)

        monkeypatch.setattr(project_purge, "soft_limit_reached", lambda: False)
        await project_purge.ProjectPurger(factory, target.id, project_purge.BATCH_SIZE).run()
        await project_purge.ProjectPurger(factory, target.id, project_purge.BATCH_SIZE).run()
        async with factory() as session:
            assert await session.get(Project, target.id) is None
            assert await _children(session, target) == (0, 0, 0)
            assert await _cascade_counts(session, neighbour.id) == neighbour_counts
            assert await session.get(Attachment, attachment_id) is not None
            assert await session.get(MirroredIssue, link_id) is None
            mail = await session.get_one(InboundMessage, mail_id)
            assert mail.project_id is None and mail.issue_id is None
            done = (
                await session.scalars(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.project_id == target.id, SecurityAuditLog.event_type == "project_deleted"
                    )
                )
            ).one()
            for table in ("issues", "journals", "journal_details"):
                assert done.details["counts"][f"public.{table}"] == 20000
            replacement = await ProjectService().create(
                session, ProjectCreate(name="Replacement", identifier=target.identifier, key=target.key)
            )
            assert replacement.id != target.id
            assert max(transactions) == 2000
            assert all(value <= 2000 for value in transactions)
    finally:
        if event.contains(db_engine.sync_engine, "after_cursor_execute", record):
            event.remove(db_engine.sync_engine, "after_cursor_execute", record)
            event.remove(db_engine.sync_engine, "begin", start)
        async with factory.begin() as session:
            if attachment_id is not None:
                await session.execute(delete(Attachment).where(Attachment.id == attachment_id))
            if mail_id is not None:
                await session.execute(delete(InboundMessage).where(InboundMessage.id == mail_id))
            for project in (target, neighbour):
                if project is None:
                    continue
                await session.execute(
                    delete(ProjectKeyRefreshRequest).where(ProjectKeyRefreshRequest.project_id == project.id)
                )
                if (row := await session.get(Project, project.id)) is not None:
                    await clean_conversations(session, project.id)
                    await session.delete(row)
            if actor is not None:
                await session.execute(delete(User).where(User.id == actor.id))
            if lookups:
                await session.execute(delete(TimeEntryActivity).where(TimeEntryActivity.id == activity.id))
                await session.execute(delete(Tracker).where(Tracker.id == lookups["tracker_id"]))
                await session.execute(delete(IssueStatus).where(IssueStatus.id == lookups["status_id"]))
                await session.execute(delete(IssuePriority).where(IssuePriority.id == lookups["priority_id"]))


@pytest.mark.serial
async def test_reparent_waits_and_refuses_a_project_now_deleting(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    parent = ProjectFactory.build()
    child = ProjectFactory.build()
    actor = UserFactory.build(is_admin=True)
    async with factory.begin() as setup:
        setup.add_all((parent, child, actor))
    try:
        async with factory() as deleting, factory() as moving:
            pid = await moving.scalar(text("SELECT pg_backend_pid()"))
            assert pid is not None
            source = await moving.get_one(Project, child.id)
            await project_purge.request_purge(deleting, parent, actor, None)
            move = asyncio.create_task(ProjectService()._reparent(moving, source, parent.id))
            try:
                await wait_on_lock(db_engine, pid)
                await deleting.commit()
                with pytest.raises(NotFoundError):
                    await asyncio.wait_for(move, timeout=5)
            finally:
                if not move.done():
                    move.cancel()
                    await asyncio.gather(move, return_exceptions=True)
        await project_purge.purge(db_engine, parent.id)
        async with factory() as check:
            assert await check.get(Project, parent.id) is None
            assert (await check.get_one(Project, child.id)).parent_id is None
    finally:
        async with factory.begin() as cleanup:
            await cleanup.execute(delete(Project).where(Project.id.in_([child.id, parent.id])))
            await cleanup.execute(delete(User).where(User.id == actor.id))


@pytest.mark.serial
async def test_only_one_worker_attempts_purge_and_errors_are_recorded(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    target = ProjectFactory.build()
    target.deleting_at = utcnow()
    target.purge_last_error = "Old error"
    async with factory.begin() as setup:
        setup.add(target)

    entered, finish = asyncio.Event(), asyncio.Event()

    async def failing_run(_self: project_purge.ProjectPurger) -> None:
        entered.set()
        await finish.wait()
        raise RuntimeError("Private row content")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(project_purge.ProjectPurger, "run", failing_run)
            first = asyncio.create_task(project_purge.purge(db_engine, target.id))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                async with factory() as check:
                    assert (await check.get_one(Project, target.id)).purge_last_error is None
                await asyncio.wait_for(project_purge.purge(db_engine, target.id), timeout=5)
            finally:
                finish.set()
                with pytest.raises(RuntimeError, match="Private row content"):
                    await asyncio.wait_for(first, timeout=5)
        async with factory() as check:
            project = await check.get_one(Project, target.id)
            assert project.purge_attempts == 1
            assert project.purge_attempted_at is not None
            assert project.purge_last_error == "RuntimeError"
        await project_purge.purge(db_engine, target.id)
        async with factory() as check:
            assert await check.get(Project, target.id) is None
    finally:
        async with factory.begin() as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == target.id))


@pytest.mark.serial
async def test_a_purge_preserves_the_original_failure_if_recording_fails(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    target = ProjectFactory.build()
    target.deleting_at = utcnow()
    async with factory.begin() as setup:
        setup.add(target)

    async def fail(_purger: project_purge.ProjectPurger) -> None:
        raise RuntimeError("Private row content")

    async def fail_to_record(*_args: object) -> None:
        raise OSError("Private storage details")

    monkeypatch.setattr(project_purge.ProjectPurger, "run", fail)
    monkeypatch.setattr(project_purge, "_record_error", fail_to_record)
    try:
        with pytest.raises(RuntimeError, match="Private row content"):
            await project_purge.purge(db_engine, target.id)
        assert "failed with RuntimeError; recording it failed with OSError" in caplog.text
        assert "Private" not in caplog.text
    finally:
        async with factory.begin() as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == target.id))


@pytest.mark.parametrize(
    ("chat_count", "link_count", "size", "removed"),
    [(51, 51, 2000, 50), (1, 5, 3, 3)],
    ids=("conversation-bound", "row-bound"),
)
async def test_issue_deletion_waits_for_every_link_batch(
    db_session: AsyncSession, chat_count: int, link_count: int, size: int, removed: int
) -> None:
    target, neighbour, actor = ProjectFactory.build(), ProjectFactory.build(), UserFactory.build()
    db_session.add_all((target, neighbour, actor))
    await db_session.flush()
    issue_id = (await _add_issue(db_session, target, actor)).id
    chat_ids = [
        (await conversations.create(db_session, kind="chat", project_id=neighbour.id, access="members")).id
        for _ in range(chat_count)
    ]
    db_session.add_all(
        PassageLink(
            conversation_id=chat_ids[index % chat_count],
            excerpt_id=index + 1,
            link_type="discussed",
            target_issue_id=issue_id,
        )
        for index in range(link_count)
    )
    await db_session.flush()
    plan = await project_purge.core_plan(db_session)
    execute = project_purge._issue_batch(plan.delete("issues", handled_child=("passage_links", ("target_issue_id",))))

    with recorded(db_session, "FOR UPDATE") as locked:
        assert await execute(db_session, target.id, size) == {"public.passage_links": removed}
    chat_locks = [statement for statement, _ in locked if "FROM conv.conversations" in statement]
    assert len(chat_locks) == min(chat_count, removed)
    assert await db_session.scalar(select(Issue.id).where(Issue.id == issue_id)) == issue_id
    assert await execute(db_session, target.id, size) == {
        "public.passage_links": link_count - removed,
        "public.issues": 1,
    }
    assert await db_session.scalar(select(Issue.id).where(Issue.id == issue_id)) is None
    assert set(await conversations.ids_of_project(db_session, neighbour.id)) == set(chat_ids)
