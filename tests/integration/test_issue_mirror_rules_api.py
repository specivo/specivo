"""Saving mirror rules and trying them on a mirrored issue, over the API."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select, update

from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus
from specivo.models.repository import RepositoryIntegration
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.tag import Tag, TagLink
from specivo.models.workflow import WorkflowTransition
from specivo.services.issue_mirror.page_data import page_data
from specivo.services.issue_mirror.settings import mirror_settings
from specivo.services.repository_git_membership import git_role_id, issue_mirror_role
from tests.factories.lookups import TrackerFactory
from tests.integration import issue_mirror_support as support
from tests.integration import test_issue_mirror_mapping as mapping
from tests.integration.issue_mirror_support import block, connect, deliver, errors, repositories_path
from tests.integration.test_issue_mirror_mapping import connected, every_rule, labels, rule, save
from tests.integration.test_issue_mirror_updates import change, edit, the_issue, the_link

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued
targets = mapping.targets

BLOCK = "settings.issue_mirror"


async def refused(client, mirror, integration, **more: Any) -> tuple[str, str | None]:
    resp = await save(client, mirror, integration, **more)
    assert resp.status_code == 422, resp.text
    first = errors(resp.json())[0]
    return first["field"], (first.get("details") or {}).get("reason")


class TestSaving:
    async def test_the_rules_come_back_as_sent_and_are_audited(self, client, db_session, mirror, targets):
        integration = await connect(client, db_session, mirror)
        rules = every_rule(targets, mirror)
        filters = {"with_labels": ["accepted"], "without_labels": [], "skip_bots": True}
        resp = await save(client, mirror, integration, rules=rules, filters=filters, milestones=True)
        assert resp.status_code == 200, resp.text
        stored = resp.json()["settings"]["issue_mirror"]
        assert (stored["rules"], stored["filters"], stored["milestones"]) == (rules, filters, True)
        row = (
            await db_session.execute(select(SecurityAuditLog).order_by(SecurityAuditLog.id.desc()).limit(1))
        ).scalar_one()
        assert row.details["rules"][0] == ["label", "tracker", targets.feature.id]
        assert "enhancement" not in str(row.details) and "accepted" not in str(row.details)

    async def test_settings_of_the_earlier_version_still_load(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        old = {key: value for key, value in integration.settings["issue_mirror"].items()}
        for key in ("rules", "filters", "milestones"):
            del old[key]
        integration.settings = {**integration.settings, "issue_mirror": old}
        await db_session.commit()
        read = mirror_settings(integration)
        assert read is not None and read.enabled and read.rules == [] and not read.milestones
        assert not read.filters.with_labels and not read.filters.skip_bots

    @pytest.mark.parametrize(
        ("changes", "field"),
        [
            ({"rules": [{"source": "label", "value": "x", "target": "status", "target_id": 1}]}, "rules.0.target"),
            ({"rules": [{"source": "type", "value": "x", "target": "tag", "target_id": 1}]}, "rules.0.target"),
            ({"rules": [{"source": "state", "value": "done", "target": "status", "target_id": 1}]}, "rules.0.value"),
            ({"rules": [{"source": "label", "value": "  ", "target": "tag", "target_id": 1}]}, "rules.0.value"),
            ({"rules": [{"source": "label", "value": "a\x00b", "target": "tag", "target_id": 1}]}, "rules.0.value"),
            ({"rules": [{"source": "label", "value": "x", "target": "tag", "target_id": 2**31}]}, "rules.0.target_id"),
            ({"rules": [{"source": "label", "value": "x", "target": "tag", "target_id": "1"}]}, "rules.0.target_id"),
            ({"rules": [{"source": "label", "value": "x", "target": "tag", "target_id": 1, "y": 1}]}, "rules.0.y"),
            ({"rules": [{"source": "label", "value": "x", "target": "tag", "target_id": 1}] * 101}, "rules"),
            ({"filters": {"with_labels": ["a\x00b"]}}, "filters.with_labels"),
            ({"filters": {"odd": True}}, "filters.odd"),
            ({"tracker_id": 2**31}, "tracker_id"),
            ({"notify_user_ids": [2**31]}, "notify_user_ids.0"),
            ({"milestones": "yes"}, "milestones"),
        ],
    )
    async def test_the_shape_is_strict(self, client, db_session, mirror, changes, field):
        integration = await connect(client, db_session, mirror)
        assert (await refused(client, mirror, integration, **changes))[0] == f"{BLOCK}.{field}"

    async def test_every_target_is_checked(self, client, db_session, mirror, targets):
        integration = await connect(client, db_session, mirror)
        bare = TrackerFactory.build(name="Ghm Bare", default_status_id=None)
        elsewhere = Tag(project_id=mirror.other.id, name="elsewhere")
        db_session.add_all([bare, elsewhere])
        targets.urgent.active = False
        await db_session.commit()
        good = rule("label", "ok", "tag", targets.ui)
        for bad, reason in (
            ({**good, "target": "tracker", "target_id": 2_000_000_000}, "unknown_target"),
            (rule("type", "Bug", "tracker", bare), "tracker_without_default_status"),
            (rule("label", "x", "priority", targets.urgent), "unknown_target"),
            (rule("label", "x", "tag", elsewhere), "unknown_target"),
            (
                {**good, "source": "state", "value": "completed", "target": "status", "target_id": 2_000_000_000},
                "unknown_target",
            ),
            ({**good, "source": "assignee", "target": "assignee", "target_id": 2_000_000_000}, "unknown_person"),
        ):
            assert await refused(client, mirror, integration, rules=[good, bad]) == (
                f"{BLOCK}.rules.1.target_id",
                reason,
            )

    async def test_an_assignee_from_outside_the_project_is_refused(self, client, db_session, mirror, targets):
        integration = await connect(client, db_session, mirror)
        from tests.factories.user import UserFactory

        outsider = UserFactory.build(login="ghm_outsider")
        db_session.add(outsider)
        await db_session.commit()
        field, reason = await refused(
            client, mirror, integration, rules=[rule("assignee", "casey-example", "assignee", outsider)]
        )
        assert field == f"{BLOCK}.rules.0.target_id"
        assert reason in ("unknown_person", "not_assignable")

    async def test_a_rule_is_no_way_around_the_privacy_permission(self, client, db_session, mirror, targets):
        integration = await connect(client, db_session, mirror)
        targets.feature.private_by_default = True
        role = (await db_session.execute(select(Role).where(Role.name == "Ghm Manager"))).scalar_one()
        role.permissions = [name for name in role.permissions if name != "set_issues_private"]
        await db_session.commit()
        rules = [rule("label", "bug", "tracker", targets.feature)]
        assert await refused(client, mirror, integration, rules=rules) == (
            f"{BLOCK}.rules.0.target_id",
            "privacy_needs_permission",
        )

    async def test_a_target_that_is_gone_blocks_no_other_setting(self, client, db_session, mirror, targets):
        integration = await connect(client, db_session, mirror)
        rules = every_rule(targets, mirror)
        resp = await save(client, mirror, integration, rules=rules)
        assert resp.status_code == 200, resp.text
        await db_session.delete(targets.ui)
        mirror.bob.status = "locked"
        await db_session.commit()
        for changes in ({"comments": False}, {"enabled": False}):
            resp = await save(client, mirror, integration, rules=rules, notify_user_ids=[], **changes)
            assert resp.status_code == 200, resp.text
        # Turning it on again checks what the rules set, and so does a rule that names the target anew.
        gone = [index for index, one in enumerate(rules) if one["target_id"] == targets.ui.id][0]
        assert (await refused(client, mirror, integration, rules=rules, notify_user_ids=[]))[1] == "unknown_target"
        again = [{**rules[gone], "value": "another"}]
        assert await refused(client, mirror, integration, rules=again, notify_user_ids=[]) == (
            f"{BLOCK}.rules.0.target_id",
            "unknown_target",
        )

    async def test_the_page_names_the_people_and_tags_of_the_rules(self, client, db_session, mirror, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror), assignee_id=None)
        data = await page_data(db_session, [integration], mirror.manager)
        assert set(data["issue_mirror_people"]) == {str(mirror.alice.id), str(mirror.bob.id)}
        assert {row["name"] for row in data["issue_mirror_tags"].values()} == {"ui", "api"}

    async def test_the_page_knows_what_the_workflow_lets_the_mirror_do(self, client, db_session, mirror, targets):
        integration = await connected(client, db_session, mirror, [])
        assert (await page_data(db_session, [integration], mirror.manager))["issue_mirror_workflow"] is None
        ours = await issue_mirror_role(db_session)
        theirs = (await db_session.execute(select(Role).where(Role.name == "Ghm Manager"))).scalar_one()
        for role, new in ((ours, targets.done), (theirs, targets.again)):
            db_session.add(move(mirror, role, new))
        await db_session.commit()
        data = await page_data(db_session, [integration], mirror.manager)
        assert data["issue_mirror_workflow"][str(mirror.tracker.id)] == {
            "start": mirror.status.id,
            "moves": [[mirror.status.id, targets.done.id]],
        }
        assert data["issue_mirror_workflow"][str(targets.feature.id)]["moves"] == []
        assert data["issue_mirror_default_priority_id"] == mirror.priority.id
        assert (await page_data(db_session, [], mirror.manager))["issue_mirror_workflow"] is None

    async def test_the_page_opens_while_no_priority_is_active(self, client, db_session, mirror):
        integration = await connected(client, db_session, mirror, [])
        await db_session.execute(update(IssuePriority).values(active=False))
        data = await page_data(db_session, [integration], mirror.manager)
        assert data["issue_mirror_default_priority_id"] is None


def move(mirror, role: Role, new: IssueStatus) -> WorkflowTransition:
    return WorkflowTransition(
        tracker_id=mirror.tracker.id, role_id=role.id, old_status_id=mirror.status.id, new_status_id=new.id
    )


class TestSettingsVersion:
    """A form left open does not overwrite what someone else saved meanwhile."""

    async def patch(self, client, mirror, integration, **body: Any):
        path = f"{repositories_path(mirror.project)}{integration.id}/"
        return await client.patch(path, json=body, headers=mirror.headers)

    async def read(self, client, mirror, integration) -> dict[str, Any]:
        path = f"{repositories_path(mirror.project)}{integration.id}/"
        return (await client.get(path, headers=mirror.headers)).json()

    async def test_an_old_version_is_refused_and_nothing_is_saved(self, client, db_session, mirror, targets):
        integration = await connected(client, db_session, mirror, [])
        opened = (await self.read(client, mirror, integration))["settings_version"]
        resp = await save(client, mirror, integration, rules=every_rule(targets, mirror))
        saved = resp.json()
        assert saved["settings_version"] != opened

        draft = {"issue_mirror": block(mirror, rules=[])}
        resp = await self.patch(
            client, mirror, integration, settings=draft, settings_version=opened, scope="project_and_subprojects"
        )
        assert resp.status_code == 409, resp.text
        assert errors(resp.json())[0]["code"] == "repository_settings_changed"
        now = await self.read(client, mirror, integration)
        assert (now["settings"], now["scope"]) == (saved["settings"], "project")

        resp = await self.patch(client, mirror, integration, settings=draft, settings_version=now["settings_version"])
        assert resp.status_code == 200, resp.text
        assert resp.json()["settings"]["issue_mirror"]["rules"] == []

    async def test_other_settings_count_too_but_a_delivery_does_not(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        opened = (await self.read(client, mirror, integration))["settings_version"]
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        assert (await self.read(client, mirror, integration))["settings_version"] == opened
        other = await self.patch(client, mirror, integration, settings={"commands_enabled": True})
        assert other.json()["settings_version"] != opened
        resp = await self.patch(client, mirror, integration, settings={}, settings_version=opened)
        assert resp.status_code == 409

    async def test_an_old_page_writes_no_old_address_back(self, client, db_session, mirror, targets):
        integration = await connected(client, db_session, mirror, [])
        opened = await self.read(client, mirror, integration)
        address = {"repo_full_name": "acme/moved", "repo_url": "https://forge.example.com/acme/moved"}
        for change_made in (address, {"scope": "project_and_subprojects"}):
            version = (await self.read(client, mirror, integration))["settings_version"]
            resp = await self.patch(client, mirror, integration, **change_made)
            assert resp.status_code == 200, resp.text
            assert resp.json()["settings_version"] != version
        old = {key: opened[key] for key in ("provider", "repo_full_name", "repo_url", "scope", "settings_version")}
        assert (await self.patch(client, mirror, integration, **old)).status_code == 409
        now = await self.read(client, mirror, integration)
        assert (now["repo_full_name"], now["scope"]) == ("acme/moved", "project_and_subprojects")


async def try_it(client, mirror, integration: RepositoryIntegration, headers=None, **body: Any):
    path = f"{repositories_path(mirror.project)}{integration.id}/issue-mirror/try/"
    return await client.post(path, json={"number": 8, **body}, headers=headers or mirror.headers)


async def snapshot(db, issue: Issue) -> tuple[Any, ...]:
    await db.refresh(issue)
    link = await the_link(db)
    tags = list(await db.scalars(select(TagLink.tag_id).where(TagLink.issue_id == issue.id)))
    return issue.lock_version, issue.tracker_id, issue.status_id, tags, link.applied, link.updated_at


class TestTrying:
    async def test_it_says_what_matches_and_changes_nothing(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        payload = change("opened", 0, labels=labels("enhancement", "area: ui"), assignees=[], state="open")
        payload["issue"].pop("milestone", None)
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        before = await snapshot(db_session, issue)
        rules = [rule("label", "area: ui", "tracker", mirror.tracker), *every_rule(targets, mirror)]
        draft = block(mirror, rules=rules, milestones=True, filters={"without_labels": ["AREA: UI"]})
        resp = await try_it(client, mirror, integration, issue_mirror=draft)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["issue_key"] == issue.display_key
        assert body["filtered"] == "label_excluded"
        assert "milestone" in body["unknown"] and "labels" not in body["unknown"]
        matched = {row["index"]: row["applies"] for row in body["rules"] if row["matches"]}
        # The second rule matches too, but the first decides the tracker.
        assert matched == {0: True, 1: False, 3: True}
        values = {row["field"]: (row["value"], row["rule"]) for row in body["values"]}
        assert values["tracker"] == (mirror.tracker.id, 0)
        assert values["priority"] == (mirror.priority.id, None)
        assert "version" not in values and "status" not in values
        assert body["tag_ids"] == [targets.ui.id]
        assert await snapshot(db_session, issue) == before

    async def test_the_stored_rules_and_a_status_out_of_reach(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        await edit(db_session, mirror, await the_issue(db_session, mirror), status_id=targets.again.id)
        payload = change("closed", 1, state="closed", state_reason="completed")
        await deliver(client, db_session, mirror, integration, payload, queued)
        role = (await db_session.execute(select(Role).where(Role.name == "Ghm Manager"))).scalar_one()
        db_session.add(
            WorkflowTransition(
                tracker_id=mirror.tracker.id,
                role_id=role.id,
                old_status_id=mirror.status.id,
                new_status_id=targets.done.id,
            )
        )
        await db_session.commit()
        body = (await try_it(client, mirror, integration)).json()
        status = next(row for row in body["values"] if row["field"] == "status")
        assert (status["value"], status["allowed"]) == (targets.done.id, False)

    async def test_a_tracker_the_workflow_refuses(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        opened = change("opened", 0, labels=labels("enhancement"))
        await deliver(client, db_session, mirror, integration, opened, queued)
        draft = block(mirror, rules=every_rule(targets, mirror))

        async def allowed() -> bool:
            body = (await try_it(client, mirror, integration, issue_mirror=draft)).json()
            tracker = next(row for row in body["values"] if row["field"] == "tracker")
            assert (tracker["value"], tracker["rule"]) == (targets.feature.id, 0)
            return tracker["allowed"]

        assert await allowed()
        role = await issue_mirror_role(db_session)
        db_session.add(move(mirror, role, targets.done))
        await db_session.commit()
        assert not await allowed()
        # The workflow of the other tracker knows the issue's status now.
        there = move(mirror, role, targets.done)
        there.tracker_id = targets.feature.id
        db_session.add(there)
        await db_session.commit()
        assert await allowed()

    async def test_rules_are_tried_before_mirroring_is_on_as_if_it_were(
        self, client, db_session, mirror, queued, targets
    ):
        rules = every_rule(targets, mirror)
        integration = await connected(client, db_session, mirror, rules)
        opened = change("opened", 0, labels=labels("enhancement"), assignees=[{"login": "casey-example"}])
        await deliver(client, db_session, mirror, integration, opened, queued)
        await edit(db_session, mirror, await the_issue(db_session, mirror), tracker_id=mirror.tracker.id)
        there = move(mirror, await issue_mirror_role(db_session), targets.done)
        there.tracker_id = targets.feature.id
        db_session.add(there)
        await db_session.commit()

        async def tried() -> tuple[dict[str, tuple[Any, bool]], list[Any]]:
            resp = await try_it(client, mirror, integration, issue_mirror=block(mirror, rules=rules))
            assert resp.status_code == 200, resp.text
            values = {row["field"]: (row["value"], row["allowed"]) for row in resp.json()["values"]}
            return values, [row["problem"] for row in resp.json()["rules"]]

        while_on = await tried()
        assert while_on[0]["tracker"] == (targets.feature.id, True)
        assert while_on[0]["assignee"][0] == mirror.bob.id
        resp = await save(client, mirror, integration, rules=rules, enabled=False)
        assert resp.status_code == 200, resp.text
        assert await git_role_id(db_session, mirror.project.id) is None
        assert await tried() == while_on

    async def test_what_is_only_a_guess_is_said(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        opened = change("opened", 0, labels=labels("urgent"), milestone={"title": "Release 1.0"})
        await deliver(client, db_session, mirror, integration, opened, queued)
        draft = block(mirror, rules=every_rule(targets, mirror), milestones=True)
        body = (await try_it(client, mirror, integration, issue_mirror=draft)).json()
        assert "tracker" not in body["unsure"] and "version" not in body["unsure"]
        version = next(row for row in body["values"] if row["field"] == "version")
        assert (version["value"], version["name"]) == (targets.version.id, "Release 1.0")

        # As an issue mirrored before labels were remembered.
        link = await the_link(db_session)
        link.applied = {key: value for key, value in link.applied.items() if key != "seen"}
        await db_session.commit()
        body = (await try_it(client, mirror, integration, issue_mirror=draft)).json()
        assert body["unsure"] == ["assignee", "priority", "status", "tag", "tracker", "version"]
        plain = (await try_it(client, mirror, integration, issue_mirror=block(mirror))).json()
        assert plain["unsure"] == []

    async def test_a_target_that_is_gone_is_named(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, every_rule(targets, mirror))
        await deliver(client, db_session, mirror, integration, change("opened", 0, labels=labels("area: ui")), queued)
        await db_session.delete(targets.ui)
        await db_session.commit()
        body = (await try_it(client, mirror, integration)).json()
        row = body["rules"][2]
        assert (row["matches"], row["applies"], row["problem"]) == (True, False, "unknown_target")
        assert body["tag_ids"] == []

    async def test_who_may_ask_about_what(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        assert (await try_it(client, mirror, integration, number=9)).status_code == 404
        reader = await support.login_headers(client, "ghm_alice")
        assert (await try_it(client, mirror, integration, headers=reader)).status_code == 403
        # A private issue the manager cannot see is not there for them.
        issue = await the_issue(db_session, mirror)
        issue.is_private = True
        await db_session.commit()
        hidden = await try_it(client, mirror, integration)
        assert hidden.status_code == 404
        assert hidden.json()["errors"] == (await try_it(client, mirror, integration, number=9)).json()["errors"]

    async def test_a_draft_names_only_people_the_viewer_knows(self, client, db_session, mirror, queued, targets):
        integration = await connected(client, db_session, mirror, [])
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        stranger = {"source": "assignee", "value": "casey-example", "target": "assignee", "target_id": 2_000_000_000}
        resp = await try_it(client, mirror, integration, issue_mirror=block(mirror, rules=[stranger]))
        assert resp.status_code == 422
        assert errors(resp.json())[0]["details"]["reason"] == "unknown_person"
