"""Private note readers share the issue history's bound-agent visibility."""

from dataclasses import dataclass
from datetime import timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.realtime.events import Audience
from specivo.realtime.topics import Grant, audience_allows, authorise, parse_topic
from specivo.services import acting_principal, decision_items, decision_service
from specivo.services.entity_link_people import PEOPLE_EDGES_SETTING
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.knowledge_health_access import reader_access
from specivo.services.knowledge_health_report import report
from specivo.services.notification_render import render_notifications
from specivo.services.notification_store import NotificationStore
from specivo.services.private_note_access import NoteGrant
from specivo.services.ref_resolution import resolve_refs
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = pytest.mark.integration


@dataclass
class World:
    project: Project
    issue: Issue
    agent: User
    public: Journal
    private: Journal

    @property
    def principal(self):
        return acting_principal.account_principal(self.agent)

    def anchor(self, sequence: int) -> str:
        return f"{self.issue.display_key}#{sequence}"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    project = ProjectFactory.build(is_public=False, settings={PEOPLE_EDGES_SETTING: ["commenter"]})
    person = UserFactory.build()
    status = StatusFactory.build()
    priority = PriorityFactory.build()
    role = Role(name="Bound note reader", permissions=["view_issues"])
    db.add_all([project, person, status, priority, role])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    agent = ServiceAccountFactory.build(is_admin=True, works_for_id=person.id)
    tracker = TrackerFactory.build(default_status_id=status.id)
    db.add_all([agent, tracker])
    await db.flush()
    for user in (person, agent):
        member = Member(user_id=user.id, project_id=project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        author_id=person.id,
        status_id=status.id,
        tracker_id=tracker.id,
        priority_id=priority.id,
    )
    db.add(issue)
    await db.flush()

    now = utcnow()
    public = Journal(
        issue_id=issue.id,
        project_id=project.id,
        user_id=agent.id,
        sequence=1,
        notes="Public comment",
        created_at=now - timedelta(minutes=1),
    )
    private = Journal(
        issue_id=issue.id,
        project_id=project.id,
        user_id=agent.id,
        sequence=2,
        notes=f"Private comment links to {project.key}-777",
        created_at=now,
        is_private=True,
        on_behalf_of_id=person.id,
    )
    db.add_all([public, private])
    await db.flush()
    return World(project, issue, agent, public, private)


async def test_comments_stay_readable_to_the_report_without_issue_tracking(db_session, world):
    """The comments of wiki pages are read through the same grant, so it cannot depend on the issues module."""
    await db_session.execute(delete(EnabledModule).where(EnabledModule.project_id == world.project.id))
    reader = AdminUserFactory.build()
    db_session.add(reader)
    await db_session.flush()
    access = await reader_access(db_session, reader, world.project)
    assert (access.issues, access.note_grant) == (False, NoteGrant.ALL)


async def test_report_hides_link_targets_from_bound_private_notes(db_session, world):
    await EntityLinkService().rebuild_source(db_session, "journal", world.private.id)
    without_binding = await report(db_session, world.agent, world.project, rules=["broken_link"])
    assert without_binding.items[0].finding.facts["targets"] == [f"{world.project.key}-777"]

    with acting_principal.bound(world.principal):
        bounded = await report(db_session, world.agent, world.project, rules=["broken_link"])
    assert bounded.total_count == 0


async def test_ref_resolution_hides_bound_private_note_anchors(db_session, world):
    with acting_principal.bound(world.principal):
        public, private, missing = await resolve_refs(db_session, world.agent, [world.anchor(n) for n in (1, 2, 3)])
    assert public.visible and public.url.endswith(f"#journal-{world.public.id}")
    assert (private.visible, private.current, private.url, private.updated_at) == (
        missing.visible,
        missing.current,
        missing.url,
        missing.updated_at,
    )


async def test_decision_source_selection_hides_bound_private_notes(db_session, world):
    with acting_principal.bound(world.principal):
        public = await decision_items.resolve_source(db_session, world.agent, world.anchor(1))
        assert public.journal_id == world.public.id
        for seq in (2, 3):
            with pytest.raises(AppError) as error:
                await decision_items.resolve_source(db_session, world.agent, world.anchor(seq))
            assert (error.value.status_code, error.value.code) == (422, "source_not_found")


async def test_decision_readers_hide_bound_private_note_sources(db_session, world):
    decisions = [
        Decision(
            project_id=world.project.id,
            number=note.sequence,
            title="Publish the schedule",
            statement="Publish today",
            source_journal_id=note.id,
            author_id=world.agent.id,
        )
        for note in (world.public, world.private)
    ]
    db_session.add_all(decisions)
    await db_session.flush()
    with acting_principal.bound(world.principal):
        sources = [decision_items.stored_source(decision) for decision in decisions]
        view = await decision_items.load_sources_view(db_session, world.agent, sources)
        assert set(view.comments) == {world.public.id}


async def test_decision_filter_hides_ties_via_bound_private_notes(db_session, world):
    for note in (world.public, world.private):
        db_session.add(
            Decision(
                project_id=world.project.id,
                number=note.sequence,
                title="Publish the schedule",
                statement="Publish today",
                source_journal_id=note.id,
                author_id=world.agent.id,
            )
        )
    await db_session.flush()
    with acting_principal.bound(world.principal):
        clause = await decision_service.tied_clause(db_session, world.agent, ("issue", world.issue.id))
        numbers = await db_session.scalars(select(Decision.number).where(clause))
    assert list(numbers) == [1]


@pytest.fixture
async def rows(db_session, world):
    notifications = [
        Notification(
            user_id=world.agent.id,
            kind="comment",
            reason="watching",
            project_id=world.project.id,
            issue_id=world.issue.id,
            journal_id=note.id,
            group_key=f"note:{note.id}",
        )
        for note in (world.public, world.private)
    ]
    db_session.add_all(notifications)
    await db_session.flush()
    return notifications


async def test_notification_render_hides_bound_private_note_excerpt(db_session, world, rows):
    with acting_principal.bound(world.principal):
        public, private = await render_notifications(db_session, world.agent, rows)
    assert public.excerpt == world.public.notes
    assert private.excerpt is None
    assert private.url and "#journal-" not in private.url


async def test_notification_store_hides_bound_private_note_rows(db_session, world, rows):
    with acting_principal.bound(world.principal):
        page = await NotificationStore().list_page(db_session, world.agent.id)
    assert [row.id for row in page.items] == [rows[0].id]


async def test_realtime_hides_bound_private_note_events(db_session, world):
    grant = await authorise(db_session, world.agent.id, parse_topic(f"project:{world.project.key}"))
    assert isinstance(grant, Grant)

    def audience(private: bool) -> Audience:
        return Audience(
            project_id=world.project.id, is_private=False, private_note=private, note_author_id=world.agent.id
        )

    assert audience_allows(grant, world.agent.id, audience(False))
    assert not audience_allows(grant, world.agent.id, audience(True))


async def test_people_edges_exclude_bound_private_note_counts_and_times(db_session, world):
    item = ("issue", world.issue.id)
    unrestricted = await EntityLinkService().get_links(db_session, world.agent, item, kinds=["commented"])
    edge = next(edge for edge in unrestricted.edges if edge.kind == "commented")
    assert (edge.label, edge.at) == ("2", world.private.created_at)
    with acting_principal.bound(world.principal):
        graph = await EntityLinkService().get_links(db_session, world.agent, item, kinds=["commented"])
    edge = next(edge for edge in graph.edges if edge.kind == "commented")
    assert (edge.label, edge.at) == ("1", world.public.created_at)
