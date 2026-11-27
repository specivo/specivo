"""Notification preferences: defaults, lookup order, storing the document, and the effect on the writer.

A private project ``NPS`` (and ``NPO``, which ``user`` may not see) with one
issue. ``user`` and ``watcher`` are members; ``watcher`` watches the issue.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import bindparam, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification, NotificationPreference
from specivo.models.project import EnabledModule, Project, ProjectKeyAlias
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.schemas.notification import NotificationPreferencesIn
from specivo.services import notification_preferences as prefs
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.domain_events import IssueEvent, IssueSnapshot
from specivo.services.notification_writer import write_for_event
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

DEFAULTS = {
    "direct": {"in_app": True, "email": True},
    "comments": {"in_app": True, "email": True},
    "changes": {"in_app": True, "email": False},
    "system": {"in_app": True, "email": True},
}


@dataclass
class World:
    project: Project
    other: Project
    user: User
    watcher: User
    actor: User
    issue: Issue


async def _member(db: AsyncSession, project: Project, user: User) -> None:
    role = Role(name=f"NPS-{project.key}-{user.login}", permissions=["view_issues"], builtin=0, issues_visibility="all")
    db.add(role)
    await db.flush()
    member = Member(project_id=project.id, user_id=user.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="NPS Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="NPS Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="NPS Normal")
    project = ProjectFactory.build(key="NPS", identifier="nps", name="Prefs Service", is_public=False)
    other = ProjectFactory.build(key="NPO", identifier="npo", name="Prefs Other", is_public=False)
    db.add_all([tracker, priority, project, other])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    users = {
        name: UserFactory.build(login=f"nps_{name}", status="active", email=f"nps_{name}@example.com")
        for name in ("user", "watcher", "actor")
    }
    db.add_all(users.values())
    await db.flush()
    for user in users.values():
        await _member(db, project, user)
    issue: Issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        subject="NPS subject",
        author_id=users["actor"].id,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
    )
    db.add(issue)
    await db.flush()
    db.add(Watcher(issue_id=issue.id, user_id=users["watcher"].id))
    await db.commit()
    clear_role_cache(db)
    return World(project, other, users["user"], users["watcher"], users["actor"], issue)


def _doc(**fields: Any) -> NotificationPreferencesIn:
    return NotificationPreferencesIn.model_validate(fields)


async def _stored(db: AsyncSession, user: User) -> dict[tuple[int | None, str], tuple[bool, bool]]:
    rows = await db.execute(
        select(
            NotificationPreference.project_id,
            NotificationPreference.category,
            NotificationPreference.in_app,
            NotificationPreference.email,
        ).where(NotificationPreference.user_id == user.id)
    )
    return {(p, c): (i, e) for p, c, i, e in rows}


# ---------------------------------------------------------------------------
# Defaults and reading
# ---------------------------------------------------------------------------


async def test_a_new_user_reads_the_defaults_and_nothing_is_stored(db_session, w):
    doc = await prefs.read_preferences(db_session, w.user)

    assert doc.model_dump(mode="json") == {
        "categories": DEFAULTS,
        "projects": {},
        "agent_activity": "all",
        "email_delay_minutes": 10,
        "live_announcements": True,
    }
    assert await _stored(db_session, w.user) == {}
    assert "notifications" not in (w.user.preferences or {})


@pytest.mark.parametrize(
    ("stored", "activity", "delay", "live"),
    [
        ({"agent_activity": "bogus", "email_delay_minutes": "x", "live_announcements": "yes"}, "all", 10, True),
        ({"agent_activity": "none", "email_delay_minutes": 90, "live_announcements": False}, "none", 60, False),
        ({"email_delay_minutes": True}, "all", 10, True),
        ({"email_delay_minutes": -5}, "all", 0, True),
    ],
)
async def test_unreadable_user_settings_fall_back(db_session, w, stored, activity, delay, live):
    w.user.preferences = {"notifications": stored}

    assert prefs.agent_activity(w.user) == activity
    assert prefs.email_delay_minutes(w.user) == delay
    assert prefs.live_announcements(w.user) is live


async def test_a_settings_value_that_is_not_a_dict_reads_as_defaults(db_session, w):
    w.user.preferences = {"notifications": ["all"]}
    assert prefs.agent_activity(w.user) == "all"
    assert prefs.live_announcements(w.user) is True


# ---------------------------------------------------------------------------
# Lookup order
# ---------------------------------------------------------------------------


async def test_lookup_order_is_project_then_global_then_default(db_session, w):
    db_session.add_all(
        [
            NotificationPreference(user_id=w.user.id, project_id=None, category="comments", in_app=False, email=False),
            NotificationPreference(user_id=w.user.id, project_id=None, category="changes", in_app=False, email=True),
            NotificationPreference(
                user_id=w.user.id, project_id=w.project.id, category="changes", in_app=True, email=True
            ),
            # Another project's row never applies here.
            NotificationPreference(
                user_id=w.user.id, project_id=w.other.id, category="direct", in_app=True, email=False
            ),
        ]
    )
    await db_session.flush()

    wanted = {(w.user.id, c) for c in ("direct", "comments", "changes", "system")}
    channels = await prefs.resolve_channels(db_session, w.project.id, wanted)

    assert channels == {
        (w.user.id, "direct"): (True, True),  # default
        (w.user.id, "comments"): (False, False),  # global
        (w.user.id, "changes"): (True, True),  # project
        (w.user.id, "system"): (True, True),  # default
    }
    assert await prefs.resolve_channels(db_session, w.project.id, []) == {}


# ---------------------------------------------------------------------------
# Writing the document
# ---------------------------------------------------------------------------


async def test_a_global_choice_equal_to_the_default_is_not_stored(db_session, w):
    await prefs.update_preferences(db_session, w.user, _doc(categories=DEFAULTS))
    assert await _stored(db_session, w.user) == {}

    doc = await prefs.update_preferences(
        db_session, w.user, _doc(categories={"changes": {"in_app": False, "email": True}})
    )
    assert doc.categories["changes"].model_dump() == {"in_app": False, "email": True}
    assert await _stored(db_session, w.user) == {(None, "changes"): (False, True)}

    # Back to the default: the row goes, so a later change of the default applies.
    await prefs.update_preferences(db_session, w.user, _doc(categories={"changes": DEFAULTS["changes"]}))
    assert await _stored(db_session, w.user) == {}


async def test_a_category_left_out_is_unchanged(db_session, w):
    await prefs.update_preferences(db_session, w.user, _doc(categories={"comments": {"in_app": True, "email": False}}))
    await prefs.update_preferences(db_session, w.user, _doc(categories={"changes": {"in_app": True, "email": True}}))

    assert await _stored(db_session, w.user) == {(None, "comments"): (True, False), (None, "changes"): (True, True)}


async def test_a_project_entry_replaces_that_projects_overrides(db_session, w):
    doc = await prefs.update_preferences(
        db_session,
        w.user,
        _doc(
            projects={
                "nps": {"changes": {"in_app": False, "email": False}, "comments": {"in_app": True, "email": True}}
            }
        ),
    )
    assert doc.model_dump(mode="json")["projects"] == {
        "NPS": {"changes": {"in_app": False, "email": False}, "comments": {"in_app": True, "email": True}}
    }
    # A project override is stored even when it matches the global choice.
    assert await _stored(db_session, w.user) == {
        (w.project.id, "changes"): (False, False),
        (w.project.id, "comments"): (True, True),
    }

    await prefs.update_preferences(
        db_session, w.user, _doc(projects={"NPS": {"direct": {"in_app": True, "email": False}}})
    )
    assert await _stored(db_session, w.user) == {(w.project.id, "direct"): (True, False)}

    doc = await prefs.update_preferences(db_session, w.user, _doc(projects={"NPS": None}))
    assert doc.projects == {}
    assert await _stored(db_session, w.user) == {}


async def test_an_empty_project_entry_removes_its_overrides(db_session, w):
    await prefs.update_preferences(
        db_session, w.user, _doc(projects={"NPS": {"changes": {"in_app": False, "email": False}}})
    )
    await prefs.update_preferences(db_session, w.user, _doc(projects={"NPS": {}}))
    assert await _stored(db_session, w.user) == {}


async def test_user_settings_are_stored_and_defaults_removed(db_session, w):
    w.user.preferences = {"avatar_color": "#123456"}
    await db_session.flush()

    doc = await prefs.update_preferences(
        db_session, w.user, _doc(agent_activity="important", email_delay_minutes=0, live_announcements=False)
    )
    assert (doc.agent_activity, doc.email_delay_minutes, doc.live_announcements) == ("important", 0, False)
    await db_session.refresh(w.user)
    assert w.user.preferences == {
        "avatar_color": "#123456",
        "notifications": {"agent_activity": "important", "email_delay_minutes": 0, "live_announcements": False},
    }

    await prefs.update_preferences(
        db_session, w.user, _doc(agent_activity="all", email_delay_minutes=10, live_announcements=True)
    )
    await db_session.refresh(w.user)
    assert w.user.preferences == {"avatar_color": "#123456"}


async def test_a_project_the_user_cannot_see_is_not_found_and_nothing_is_written(db_session, w):
    off = {"changes": {"in_app": False, "email": False}}
    with pytest.raises(NotFoundError):
        await prefs.update_preferences(
            db_session,
            w.user,
            _doc(categories={"comments": {"in_app": False, "email": False}}, projects={"NPO": off}),
        )
    with pytest.raises(NotFoundError):
        await prefs.update_preferences(db_session, w.user, _doc(projects={"NOPE": off}))
    assert await _stored(db_session, w.user) == {}


@pytest.mark.parametrize("key", ["NPO", "npoold"])
async def test_removing_the_overrides_of_a_project_the_user_lost_works(db_session, w, key):
    db_session.add_all(
        [
            ProjectKeyAlias(project_id=w.other.id, old_key="NPOOLD", renamed_by_id=w.actor.id),
            NotificationPreference(
                user_id=w.user.id, project_id=w.other.id, category="changes", in_app=False, email=False
            ),
        ]
    )
    await db_session.flush()

    # NPO is not readable by the user, but the rows are theirs: by key or old key they go.
    await prefs.update_preferences(
        db_session,
        w.user,
        _doc(categories={"comments": {"in_app": True, "email": False}}, projects={key: None, "NOPE": None}),
    )

    assert await _stored(db_session, w.user) == {(None, "comments"): (True, False)}


async def test_two_keys_of_a_lost_project_are_combined_without_a_422(db_session, w):
    """The old and the current key of a project the user can no longer read: both remove, no 422."""
    db_session.add_all(
        [
            ProjectKeyAlias(project_id=w.other.id, old_key="NPOOLD", renamed_by_id=w.actor.id),
            NotificationPreference(
                user_id=w.user.id, project_id=w.other.id, category="changes", in_app=False, email=False
            ),
        ]
    )
    await db_session.flush()

    doc = await prefs.update_preferences(db_session, w.user, _doc(projects={"NPOOLD": None, "npo": None}))

    assert doc.projects == {}
    assert await _stored(db_session, w.user) == {}


@pytest.mark.parametrize("keys", [("NPO", "NPOOLD"), ("NOPE1", "NOPE2")], ids=["hidden", "missing"])
async def test_null_entries_for_projects_without_own_rows_reveal_nothing(db_session, w, keys):
    """A hidden project's key and its old key, or two keys naming nothing: skipped alike, no 422."""
    db_session.add(ProjectKeyAlias(project_id=w.other.id, old_key="NPOOLD", renamed_by_id=w.actor.id))
    db_session.add(
        # Another user's row for the hidden project is never touched.
        NotificationPreference(user_id=w.actor.id, project_id=w.other.id, category="changes", in_app=False)
    )
    await db_session.flush()

    doc = await prefs.update_preferences(db_session, w.user, _doc(projects=dict.fromkeys(keys)))

    assert doc.projects == {}
    assert await _stored(db_session, w.user) == {}
    assert await _stored(db_session, w.actor) == {(w.other.id, "changes"): (False, True)}


@pytest.mark.parametrize("second", ["nps", "NPSOLD"])
async def test_two_entries_naming_one_project_are_refused(db_session, w, second):
    db_session.add(ProjectKeyAlias(project_id=w.project.id, old_key="NPSOLD", renamed_by_id=w.actor.id))
    await db_session.flush()
    off = {"changes": {"in_app": False, "email": False}}

    with pytest.raises(ValidationError) as caught:
        await prefs.update_preferences(db_session, w.user, _doc(projects={"NPS": off, second: None}))

    assert "'NPS'" in caught.value.message and f"'{second}'" in caught.value.message
    assert await _stored(db_session, w.user) == {}


async def test_user_settings_merge_into_the_stored_document(db_session, w):
    """The settings are merged in the database, so a change made since the user was loaded is kept."""
    await db_session.execute(
        text("UPDATE users SET preferences = :p WHERE id = :id").bindparams(bindparam("p", type_=JSONB)),
        {"p": {"avatar_color": "#654321", "notifications": {"agent_activity": "none"}}, "id": w.user.id},
    )
    assert w.user.preferences.get("avatar_color") != "#654321"  # the loaded object is stale

    doc = await prefs.update_preferences(db_session, w.user, _doc(email_delay_minutes=5))

    assert w.user.preferences == {
        "avatar_color": "#654321",
        "notifications": {"agent_activity": "none", "email_delay_minutes": 5},
    }
    assert (doc.agent_activity, doc.email_delay_minutes) == ("none", 5)


async def test_a_notifications_value_that_is_not_an_object_is_replaced(db_session, w):
    await db_session.execute(
        text("UPDATE users SET preferences = :p WHERE id = :id").bindparams(bindparam("p", type_=JSONB)),
        {"p": {"notifications": ["all"]}, "id": w.user.id},
    )
    await prefs.update_preferences(db_session, w.user, _doc(live_announcements=False))
    assert w.user.preferences == {"notifications": {"live_announcements": False}}


async def test_overrides_of_a_project_the_user_lost_are_not_listed(db_session, w):
    db_session.add(
        NotificationPreference(user_id=w.user.id, project_id=w.other.id, category="changes", in_app=False, email=False)
    )
    await db_session.flush()

    assert (await prefs.read_preferences(db_session, w.user)).projects == {}


async def test_a_limited_key_changes_only_its_projects(db_session, w):
    await _member(db_session, w.other, w.user)
    await prefs.update_preferences(
        db_session,
        w.user,
        _doc(projects={"NPO": {"changes": {"in_app": False, "email": False}}}),
    )
    clear_role_cache(db_session)

    with bound_scope(ProjectScope(project_ids=frozenset({w.project.id}))):
        with pytest.raises(PermissionDeniedError):
            await prefs.update_preferences(db_session, w.user, _doc(categories=DEFAULTS))
        with pytest.raises(PermissionDeniedError):
            await prefs.update_preferences(db_session, w.user, _doc(live_announcements=False))
        with pytest.raises(NotFoundError):
            await prefs.update_preferences(db_session, w.user, _doc(projects={"NPO": {}}))
        # Removing a project outside the key is skipped, not refused.
        await prefs.update_preferences(db_session, w.user, _doc(projects={"NPO": None}))
        doc = await prefs.update_preferences(
            db_session, w.user, _doc(projects={"NPS": {"comments": {"in_app": False, "email": True}}})
        )
        # The other project's overrides are outside the key: not listed, not touched.
        assert list(doc.projects) == ["NPS"]
    clear_role_cache(db_session)

    assert set((await prefs.read_preferences(db_session, w.user)).projects) == {"NPO", "NPS"}


# ---------------------------------------------------------------------------
# The effect on the writer
# ---------------------------------------------------------------------------


async def _status_change(db: AsyncSession, w: World) -> None:
    seq = int(
        await db.scalar(select(func.coalesce(func.max(Journal.sequence), 0)).where(Journal.issue_id == w.issue.id))
    )
    journal = Journal(issue_id=w.issue.id, project_id=w.project.id, user_id=w.actor.id, notes=None, sequence=seq + 1)
    db.add(journal)
    await db.flush()
    details = (("attr", "status_id", "1", "2"),)
    await write_for_event(db, IssueEvent("updated", w.issue, w.actor, journal, IssueSnapshot.of(w.issue), details))


async def _watcher_rows(db: AsyncSession, w: World) -> list[Notification]:
    result = await db.execute(
        select(Notification).where(Notification.user_id == w.watcher.id, Notification.issue_id == w.issue.id)
    )
    return list(result.scalars().all())


async def test_in_app_off_for_changes_writes_no_row(db_session, w):
    await prefs.update_preferences(
        db_session, w.watcher, _doc(categories={"changes": {"in_app": False, "email": False}})
    )

    await _status_change(db_session, w)

    assert await _watcher_rows(db_session, w) == []


async def test_a_project_override_wins_over_the_global_choice(db_session, w):
    await prefs.update_preferences(
        db_session,
        w.watcher,
        _doc(
            categories={"changes": {"in_app": False, "email": False}},
            projects={"NPS": {"changes": {"in_app": True, "email": False}}},
        ),
    )
    await _status_change(db_session, w)
    [row] = await _watcher_rows(db_session, w)
    assert row.kind == "status_change" and row.done_at is None

    # And the other way round: on globally, off for the project.
    await prefs.update_preferences(
        db_session,
        w.watcher,
        _doc(
            categories={"changes": {"in_app": True, "email": False}},
            projects={"NPS": {"changes": {"in_app": False, "email": False}}},
        ),
    )
    row.read_at = row.created_at
    await db_session.flush()
    await _status_change(db_session, w)
    assert len(await _watcher_rows(db_session, w)) == 1


async def test_e_mail_on_for_changes_makes_status_changes_eligible(db_session, w):
    await _status_change(db_session, w)
    [row] = await _watcher_rows(db_session, w)
    assert row.email_due_at is None  # off by default
    row.read_at = row.created_at
    await db_session.flush()

    await prefs.update_preferences(db_session, w.watcher, _doc(categories={"changes": {"in_app": True, "email": True}}))
    await _status_change(db_session, w)

    rows = [r for r in await _watcher_rows(db_session, w) if r.read_at is None]
    assert len(rows) == 1 and rows[0].email_due_at is not None
