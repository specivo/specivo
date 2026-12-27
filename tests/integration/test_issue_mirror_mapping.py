"""Rules of the issue mirror on real deliveries: new issues, later changes, filters, and whose value stays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.project import Project
from specivo.models.tag import Tag, TagLink
from specivo.models.version import Version
from specivo.models.workflow import WorkflowFieldRule, WorkflowTransition
from specivo.services.issue_mirror.links import mirror_link_for_issue
from specivo.services.repository_git_membership import issue_mirror_role
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, deliver, mirrored_issues, repositories_path
from tests.integration.test_issue_mirror_updates import change, comments, connect_early, edit, the_issue, the_link

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued


@dataclass
class Targets:
    feature: Tracker
    urgent: IssuePriority
    done: IssueStatus
    again: IssueStatus
    ui: Tag
    api: Tag
    version: Version


@pytest_asyncio.fixture
async def targets(db_session, mirror) -> Targets:
    done, again = StatusFactory.build(name="Ghm Done"), StatusFactory.build(name="Ghm Again")
    urgent = PriorityFactory.build(name="Ghm Urgent", is_default=False)
    db_session.add_all([done, again, urgent])
    await db_session.flush()
    feature = TrackerFactory.build(name="Ghm Feature", default_status_id=mirror.status.id)
    ui, api = Tag(project_id=mirror.project.id, name="ui"), Tag(project_id=mirror.project.id, name="api")
    version = Version(project_id=mirror.project.id, name="Release 1.0")
    db_session.add_all([feature, ui, api, version])
    await db_session.commit()
    return Targets(feature, urgent, done, again, ui, api, version)


def rule(source: str, value: str, target: str, row: Any) -> dict[str, Any]:
    return {"source": source, "value": value, "target": target, "target_id": row.id}


def every_rule(t: Targets, mirror) -> list[dict[str, Any]]:
    return [
        rule("label", "enhancement", "tracker", t.feature),
        rule("label", "urgent", "priority", t.urgent),
        rule("label", "area: ui", "tag", t.ui),
        rule("label", "area: api", "tag", t.api),
        rule("state", "completed", "status", t.done),
        rule("state", "reopened", "status", t.again),
        rule("assignee", "casey-example", "assignee", mirror.bob),
    ]


def labels(*names: str) -> list[dict[str, Any]]:
    return [{"id": index, "name": name} for index, name in enumerate(names, 1)]


async def tag_names(db, issue: Issue) -> set[str]:
    rows = await db.scalars(
        select(Tag.name).join(TagLink, TagLink.tag_id == Tag.id).where(TagLink.issue_id == issue.id)
    )
    return set(rows)


async def connected(client, db, mirror, rules: list[dict[str, Any]], **more: Any):
    more.setdefault("assignee_id", mirror.alice.id)
    return await connect_early(client, db, mirror, mirror_block=block(mirror, rules=rules, **more))


async def save(client, mirror, integration, **more: Any):
    settings = {"issue_mirror": block(mirror, assignee_id=mirror.alice.id, **more)}
    path = f"{repositories_path(mirror.project)}{integration.id}/"
    return await client.patch(path, json={"settings": settings}, headers=mirror.headers)


class TestNewIssues:
    async def test_every_kind_of_rule(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror), milestones=True)
        payload = change(
            "opened",
            0,
            labels=labels("Enhancement", "URGENT", "area: ui", "other"),
            assignees=[{"login": "someone"}, {"login": "Casey-Example"}],
            milestone={"title": "release 1.0"},
        )
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        assert result is not None and result.reason == "mirrored"
        issue = await the_issue(db_session, mirror)
        assert issue.tracker_id == targets.feature.id
        assert issue.priority_id == targets.urgent.id
        assert issue.assigned_to_id == mirror.bob.id
        assert issue.fixed_version_id == targets.version.id
        assert issue.status_id == mirror.status.id
        assert await tag_names(db_session, issue) == {"ui"}
        assert (await mirror_link_for_issue(db_session, issue)).differs == ()

    async def test_defaults_without_a_match(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror), milestones=True)
        payload = change("opened", 0, labels=labels("other"), assignees=[], milestone={"title": "2.0"})
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.tracker_id, issue.priority_id) == (mirror.tracker.id, mirror.priority.id)
        assert (issue.assigned_to_id, issue.fixed_version_id) == (mirror.alice.id, None)
        assert not await tag_names(db_session, issue)
        # The name from GitHub is not repeated, and no version is made for it.
        assert result is not None and "no open version" in result.detail and "2.0" not in result.detail
        assert await db_session.scalar(select(func.count()).select_from(Version)) == 1

    async def test_a_milestone_counts_only_when_switched_on(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        payload = change("opened", 0, milestone={"title": "Release 1.0"})
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await the_issue(db_session, mirror)).fixed_version_id is None

    async def test_an_issue_first_seen_closed_gets_the_status(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        payload = change("closed", 1, state="closed", state_reason="completed")
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert issue.status_id == targets.done.id
        assert not await comments(db_session, issue)

    async def test_deleted_targets_give_way_to_the_defaults(self, client, db_session, mirror, queued, targets):
        rules = [
            rule("label", "bug", "tracker", targets.feature),
            rule("label", "bug", "priority", targets.urgent),
            rule("label", "bug", "tag", targets.ui),
            rule("assignee", "casey-example", "assignee", mirror.bob),
        ]
        integration = await connected(client, db_session, mirror, rules)
        for row in (targets.feature, targets.ui):
            await db_session.delete(row)
        targets.urgent.active = False
        mirror.bob.status = "locked"
        await db_session.commit()
        payload = change("opened", 0, labels=labels("bug"), assignees=[{"login": "casey-example"}])
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.tracker_id, issue.priority_id) == (mirror.tracker.id, mirror.priority.id)
        assert issue.assigned_to_id == mirror.alice.id
        assert not await tag_names(db_session, issue)
        assert result is not None
        for number, what in enumerate(("tracker", "priority", "tag", "assignee"), 1):
            assert f"The {what} of rule {number} " in result.detail

    async def test_no_rule_makes_a_private_issue_public(self, client, db_session, mirror, queued, targets):
        integration = await connected(
            client, db_session, mirror, every_rule(targets, mirror), private=True, notify_user_ids=[]
        )
        payload = change("opened", 0, labels=labels("enhancement"))
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await the_issue(db_session, mirror)).is_private is True


class TestLaterChanges:
    async def test_labels_come_and_go(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        payload = change("labeled", 1, labels=labels("enhancement", "urgent", "area: ui"))
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.tracker_id, issue.priority_id) == (targets.feature.id, targets.urgent.id)
        assert await tag_names(db_session, issue) == {"ui"}
        assert result is not None and "Updated the" in result.detail and "enhancement" not in result.detail

        await deliver(client, db_session, mirror, integration, change("unlabeled", 2, labels=[]), queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.tracker_id, issue.priority_id) == (mirror.tracker.id, mirror.priority.id)
        assert not await tag_names(db_session, issue)

    async def test_assignee_and_milestone_come_and_go(self, client, db_session, mirror, queued, targets):
        rules = every_rule(targets, mirror)
        integration = await connected(client, db_session, mirror, rules, milestones=True, assignee_id=None)
        await deliver(
            client, db_session, mirror, integration, change("opened", 0, assignees=[], milestone=None), queued
        )
        on = change("assigned", 1, assignees=[{"login": "casey-example"}], milestone={"title": "Release 1.0"})
        await deliver(client, db_session, mirror, integration, on, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.assigned_to_id, issue.fixed_version_id) == (mirror.bob.id, targets.version.id)
        await deliver(
            client, db_session, mirror, integration, change("unassigned", 2, assignees=[], milestone=None), queued
        )
        issue = await the_issue(db_session, mirror)
        assert (issue.assigned_to_id, issue.fixed_version_id) == (None, None)
        sources = await db_session.scalars(
            select(Journal.source).where(Journal.issue_id == issue.id).order_by(Journal.id)
        )
        assert set(list(sources)[-2:]) == {"forge"}

    async def test_a_field_the_payload_leaves_out_changes_nothing(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror), milestones=True)
        opened = change("opened", 0, labels=labels("enhancement", "area: ui"), milestone={"title": "Release 1.0"})
        await deliver(client, db_session, mirror, integration, opened, queued)
        payload = change("edited", 1, title="Another title")
        for key in ("labels", "milestone", "assignees", "type", "state"):
            payload["issue"].pop(key, None)
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert issue.subject == "Another title"
        assert (issue.tracker_id, issue.fixed_version_id) == (targets.feature.id, targets.version.id)
        assert await tag_names(db_session, issue) == {"ui"}

    async def test_what_the_team_changed_stays(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        issue = await the_issue(db_session, mirror)
        other = TrackerFactory.build(name="Ghm Other", default_status_id=mirror.status.id)
        db_session.add(other)
        await db_session.commit()
        await edit(db_session, mirror, issue, tracker_id=other.id)
        payload = change("labeled", 1, labels=labels("enhancement", "urgent"))
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        # Per field: the priority was not touched here and follows.
        assert (issue.tracker_id, issue.priority_id) == (other.id, targets.urgent.id)
        assert (await mirror_link_for_issue(db_session, issue)).differs == ("tracker",)
        assert result is not None and "tracker" in result.detail and "keeps its own" in result.detail

    async def test_a_tag_the_team_took_off_stays_off(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=labels("area: ui")), queued)
        issue = await the_issue(db_session, mirror)
        for link in await db_session.scalars(select(TagLink).where(TagLink.issue_id == issue.id)):
            await db_session.delete(link)
        db_session.add(TagLink(tag_id=targets.api.id, issue_id=issue.id))
        await db_session.commit()
        payload = change("labeled", 1, labels=labels("area: ui", "area: api"))
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert await tag_names(db_session, issue) == {"api"}
        # The team's own tag is not taken away with the label either.
        await deliver(client, db_session, mirror, integration, change("unlabeled", 2, labels=[]), queued)
        assert await tag_names(db_session, issue) == {"api"}

    async def test_saving_rules_rewrites_nothing(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        await deliver(
            client, db_session, mirror, integration, change("opened", 0, labels=labels("enhancement")), queued
        )
        resp = await save(client, mirror, integration, rules=every_rule(targets, mirror))
        assert resp.status_code == 200, resp.text
        await db_session.refresh(integration)
        payload = change("edited", 1, title="Another title", labels=labels("enhancement"))
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await the_issue(db_session, mirror)).tracker_id == mirror.tracker.id
        # The next change of its labels does count.
        payload = change("labeled", 2, labels=labels("enhancement", "urgent"))
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.tracker_id, issue.priority_id) == (targets.feature.id, targets.urgent.id)

    async def test_an_issue_mirrored_by_the_earlier_version(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        issue, link = await the_issue(db_session, mirror), await the_link(db_session)
        texts = ("subject", "description")
        link.applied = {key: {name: link.applied[key][name] for name in texts} for key in ("taken", "latest")}
        await db_session.commit()
        await edit(db_session, mirror, issue, priority_id=targets.urgent.id)
        await edit(db_session, mirror, issue, priority_id=mirror.priority.id)
        # An edit only teaches the link what the issue has; an event about the labels sets the fields.
        both = labels("enhancement", "urgent")
        await deliver(client, db_session, mirror, integration, change("edited", 1, labels=both), queued)
        assert (await the_issue(db_session, mirror)).tracker_id == mirror.tracker.id
        payload = change("labeled", 2, labels=labels("enhancement", "urgent", "area: ui"))
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        # Somebody worked on the priority; the tracker was never touched.
        assert (issue.tracker_id, issue.priority_id) == (targets.feature.id, mirror.priority.id)

    async def test_an_older_event_changes_no_field(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        await deliver(client, db_session, mirror, integration, change("unlabeled", 5, labels=[]), queued)
        payload = change("labeled", 3, labels=labels("enhancement"))
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        assert result is not None and result.reason == "older_event"
        assert (await the_issue(db_session, mirror)).tracker_id == mirror.tracker.id

    async def test_nothing_from_a_private_repository_reaches_a_public_issue(
        self, client, db_session, mirror, queued, targets
    ):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        project = await db_session.get(Project, mirror.project.id)
        project.is_public = True
        await db_session.commit()
        payload = change("labeled", 1, labels=labels("enhancement", "area: ui"), title="Secret", private=True)
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.tracker_id, issue.subject == "Secret") == (mirror.tracker.id, False)
        assert not await tag_names(db_session, issue)


class TestSameSecond:
    """Two events of one second, delivered in the wrong order."""

    async def test_a_label_event_does_not_reopen_the_issue(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        payload = change("closed", 1, state="closed", state_reason="completed", labels=labels("urgent"))
        await deliver(client, db_session, mirror, integration, payload, queued)
        payload = {**change("labeled", 1, state="open", labels=labels("urgent")), "label": {"name": "urgent"}}
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.status_id, issue.priority_id) == (targets.done.id, targets.urgent.id)
        assert (await the_link(db_session)).external_state == "closed"
        assert not await comments(db_session, issue)

    async def test_both_labels_and_the_last_milestone_count(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror), milestones=True)
        opened = change("opened", 0, labels=[], milestone={"title": "Another"})
        await deliver(client, db_session, mirror, integration, opened, queued)
        first, both = labels("area: ui"), labels("area: ui", "area: api")
        new = {"title": "Release 1.0"}
        for payload in (
            {**change("labeled", 1, labels=both, milestone={"title": "Another"}), "label": {"name": "area: api"}},
            {**change("labeled", 1, labels=first, milestone={"title": "Another"}), "label": {"name": "area: ui"}},
            {**change("milestoned", 2, labels=both, milestone=new), "milestone": new},
            {**change("demilestoned", 2, labels=both, milestone=None), "milestone": {"title": "Another"}},
        ):
            await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert await tag_names(db_session, issue) == {"ui", "api"}
        assert issue.fixed_version_id == targets.version.id


class TestWhoSeesIt:
    @pytest.mark.parametrize(
        ("private", "changes", "by_the_team"),
        [
            (True, (), False),
            (False, (True,), True),
            # Opened to the project and closed again: the second decision is the team's.
            (True, (False, True), True),
        ],
    )
    async def test_the_assignee_of_a_private_issue(
        self, client, db_session, mirror, queued, targets, private, changes, by_the_team
    ):
        integration = await connected(
            client, db_session, mirror, every_rule(targets, mirror), private=private, notify_user_ids=[]
        )
        await deliver(client, db_session, mirror, integration, change("opened", 0, assignees=[]), queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.is_private, issue.assigned_to_id) == (private, mirror.alice.id)
        for is_private in changes:
            await edit(db_session, mirror, issue, is_private=is_private)
        payload = change("assigned", 1, assignees=[{"login": "casey-example"}], labels=labels("urgent"))
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert issue.assigned_to_id == (mirror.alice.id if by_the_team else mirror.bob.id)
        assert issue.priority_id == targets.urgent.id
        assert result is not None and ("assignee" in result.detail and "keeps its own" in result.detail) is by_the_team

    async def test_a_public_issue_does_not_tell_what_changed_in_private(
        self, client, db_session, mirror, queued, targets
    ):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        project = await db_session.get(Project, mirror.project.id)
        project.is_public = True
        await db_session.commit()
        payload = change("labeled", 1, labels=labels("urgent", "enhancement"), private=True)
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (await mirror_link_for_issue(db_session, issue)).differs == ()

    async def test_nor_that_its_text_did(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        await edit(db_session, mirror, issue, subject="Our title")
        payload = change("edited", 1, title="Their title", private=True)
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        # The project is private: its members may know.
        assert (await mirror_link_for_issue(db_session, issue)).differs == ("subject",)

        project = await db_session.get(Project, mirror.project.id)
        project.is_public = True
        await db_session.commit()
        assert (await mirror_link_for_issue(db_session, issue)).differs == ()
        payload = change("edited", 2, title="Their other title", body="Their body", private=True)
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        assert result is not None and "keeps its own" in result.detail
        issue = await the_issue(db_session, mirror)
        assert (await mirror_link_for_issue(db_session, issue)).differs == ()

        # Private again, the issue is read only by those who may see it, and the next change is learned.
        await edit(db_session, mirror, issue, is_private=True)
        payload = change("edited", 3, title="Their other title", body="Their body", private=True)
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert "subject" in (await mirror_link_for_issue(db_session, issue)).differs

    async def test_an_unknown_repository_counts_as_private(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        await edit(db_session, mirror, issue, subject="Our title")
        project = await db_session.get(Project, mirror.project.id)
        project.is_public = True
        await db_session.refresh(integration)
        assert (await mirror_link_for_issue(db_session, issue)).differs == ("subject",)
        integration.external_repo_private = None
        await db_session.commit()
        assert (await mirror_link_for_issue(db_session, issue)).differs == ()

    async def test_a_disconnected_repository_counts_as_private(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        await edit(db_session, mirror, issue, subject="Our title")
        project = await db_session.get(Project, mirror.project.id)
        project.is_public = True
        await db_session.commit()
        assert (await mirror_link_for_issue(db_session, issue)).differs == ("subject",)
        path = f"{support.repositories_path(mirror.project)}{integration.id}/"
        assert (await client.delete(path, headers=mirror.headers)).status_code == 204
        assert (await mirror_link_for_issue(db_session, issue)).differs == ()


class TestStatus:
    async def closed_and_reopened(self, client, db, mirror, queued, integration) -> list[int]:
        seen = []
        for minute, action, state, reason in (
            (1, "closed", "closed", "completed"),
            (2, "reopened", "open", "reopened"),
        ):
            payload = change(action, minute, state=state, state_reason=reason)
            await deliver(client, db, mirror, integration, payload, queued)
            seen.append((await the_issue(db, mirror)).status_id)
        return seen

    async def test_the_mapped_status_replaces_the_comment(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        statuses = await self.closed_and_reopened(client, db_session, mirror, queued, integration)
        assert statuses == [targets.done.id, targets.again.id]
        assert not await comments(db_session, await the_issue(db_session, mirror))

    async def test_a_status_the_team_set_stays_and_a_comment_tells(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        await edit(db_session, mirror, await the_issue(db_session, mirror), status_id=targets.again.id)
        payload = change("closed", 1, state="closed", state_reason="completed")
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert issue.status_id == targets.again.id
        assert ["closed as completed" in note for note in await comments(db_session, issue)] == [True]

    async def test_an_issue_does_not_differ_in_a_status_no_rule_gives(
        self, client, db_session, mirror, queued, targets
    ):
        only_done = [rule("state", "completed", "status", targets.done)]
        integration = await connected(client, db_session, mirror, only_done)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        await self.closed_and_reopened(client, db_session, mirror, queued, integration)
        issue = await the_issue(db_session, mirror)
        assert issue.status_id == targets.done.id
        await edit(db_session, mirror, issue, status_id=targets.again.id)
        issue = await the_issue(db_session, mirror)
        assert (await mirror_link_for_issue(db_session, issue)).differs == ()

    async def test_unassigning_respects_the_new_status(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror), assignee_id=None)
        opened = change("opened", 0, assignees=[{"login": "casey-example"}])
        await deliver(client, db_session, mirror, integration, opened, queued)
        role = await issue_mirror_role(db_session)
        assert role is not None
        db_session.add(
            WorkflowFieldRule(
                tracker_id=mirror.tracker.id,
                role_id=role.id,
                status_id=targets.done.id,
                field_name="assigned_to_id",
                rule="required",
            )
        )
        await db_session.commit()
        payload = change("closed", 1, state="closed", state_reason="completed", assignees=[])
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.status_id, issue.assigned_to_id) == (targets.done.id, mirror.bob.id)
        assert result is not None and "workflow does not let Git change the assignee" in result.detail

    async def test_a_status_the_workflow_forbids_is_not_forced(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        role = await issue_mirror_role(db_session)
        assert role is not None
        # Only reopening is allowed, and only from the first status.
        db_session.add(
            WorkflowTransition(
                tracker_id=mirror.tracker.id,
                role_id=role.id,
                old_status_id=mirror.status.id,
                new_status_id=targets.again.id,
            )
        )
        await db_session.commit()
        payload = change("closed", 1, state="closed", state_reason="completed", title="Edited too")
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.status_id, issue.subject) == (mirror.status.id, "Edited too")
        assert ["closed as completed" in note for note in await comments(db_session, issue)] == [True]
        assert result is not None and "workflow does not let Git change the status" in result.detail
        payload = change("reopened", 2, state="open", state_reason="reopened", title="Edited too")
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert issue.status_id == targets.again.id
        assert len(await comments(db_session, issue)) == 1

    async def test_a_read_only_field_is_left_and_the_rest_followed(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        assigned = change("opened", 0, labels=[], assignees=[{"login": "casey-example"}])
        await deliver(client, db_session, mirror, integration, assigned, queued)
        role = await issue_mirror_role(db_session)
        assert role is not None
        for name in ("priority_id", "assigned_to_id"):
            db_session.add(
                WorkflowFieldRule(
                    tracker_id=mirror.tracker.id,
                    role_id=role.id,
                    status_id=mirror.status.id,
                    field_name=name,
                    rule="readonly",
                )
            )
        await db_session.commit()
        payload = change("labeled", 1, labels=labels("urgent"), assignees=[], title="Followed")
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.priority_id, issue.assigned_to_id) == (mirror.priority.id, mirror.bob.id)
        assert issue.subject == "Followed"
        assert result is not None and result.status == "processed"


class TestFilters:
    async def test_a_label_added_later_brings_an_issue_in(self, client, db_session, mirror, queued, targets):
        filters = {"with_labels": ["accepted"], "without_labels": ["spam"]}
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror), filters=filters)
        for payload in (
            change("opened", 0, labels=[]),
            change("labeled", 1, labels=labels("accepted", "Spam")),
        ):
            result = await deliver(client, db_session, mirror, integration, payload, queued)
            assert result is not None and (result.status, result.reason) == ("ignored", "filtered")
            assert result.clear_payload
        assert not await mirrored_issues(db_session, mirror.project)
        payload = change("unlabeled", 2, labels=labels("accepted", "enhancement"))
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await the_issue(db_session, mirror)).tracker_id == targets.feature.id
        # Mirrored once, it is followed whatever its labels are.
        payload = change("unlabeled", 3, labels=labels("spam"), title="Still followed")
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await the_issue(db_session, mirror)).subject == "Still followed"

    async def test_bots_are_skipped(self, client, db_session, mirror, queued):
        integration = await connected(client, db_session, mirror, [], filters={"skip_bots": True})
        payload = change("opened", 0, login="helper[bot]", user_type="Bot")
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        assert result is not None and result.reason == "filtered"
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        assert len(await mirrored_issues(db_session, mirror.project)) == 1

    async def test_filtering_a_mirrored_issue_out_changes_nothing(self, client, db_session, mirror, queued):
        integration = await connected(client, db_session, mirror, [])
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        resp = await save(client, mirror, integration, filters={"with_labels": ["accepted"]})
        assert resp.status_code == 200, resp.text
        await db_session.refresh(integration)
        result = await deliver(client, db_session, mirror, integration, change("opened", 0, labels=[]), queued)
        assert result is not None and result.reason == "already_mirrored"
        assert len(await mirrored_issues(db_session, mirror.project)) == 1
