"""Issue mirroring settings, ``$git``'s roles, the status line, notifications, and how mirrored issues read."""

from __future__ import annotations

from dataclasses import replace

import pytest
from sqlalchemy import select

from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_service import ApiKeyService
from specivo.services.external_images import ExternalImagesMode, ExternalImagesPolicy
from specivo.services.issue_mirror import images
from specivo.services.issue_mirror.status import mirror_status_for
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.fixtures.forge_hooks import issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import (
    block,
    connect,
    deliver,
    error_fields,
    git_user,
    mirrored_issues,
    post_issue,
    repositories_path,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# The shared fixtures.
mirror = support.mirror
queued = support.queued


async def _git_roles(db, project) -> list[str | None]:
    git = await git_user(db)
    rows = await db.execute(
        select(Role.system_key, Role.name)
        .join(MemberRole, MemberRole.role_id == Role.id)
        .join(Member, Member.id == MemberRole.member_id)
        .where(Member.user_id == git.id, Member.project_id == project.id)
        .order_by(Role.id)
    )
    return [key or name for key, name in rows.all()]


async def _patch(client, world, integration, body):
    return await client.patch(f"{repositories_path(world.project)}{integration.id}/", json=body, headers=world.headers)


class TestSettings:
    async def test_a_patch_without_the_block_keeps_it(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        resp = await _patch(client, mirror, integration, {"settings": {"commands_enabled": True}})
        assert resp.status_code == 200, resp.text
        kept = resp.json()["settings"]["issue_mirror"]
        assert (kept["enabled"], kept["tracker_id"], kept["notify_user_ids"]) == (
            True,
            mirror.tracker.id,
            [mirror.alice.id],
        )

    async def test_null_is_refused(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        resp = await _patch(client, mirror, integration, {"settings": {"issue_mirror": None}})
        assert resp.status_code == 422
        assert error_fields(resp.json()) == ["settings.issue_mirror"]

    @pytest.mark.parametrize(
        ("changes", "path"),
        [
            ({"tracker_id": None}, "settings.issue_mirror.tracker_id"),
            ({"notify_user_ids": [1, 1]}, "settings.issue_mirror.notify_user_ids"),
            ({"notify_user_ids": list(range(1, 22))}, "settings.issue_mirror.notify_user_ids"),
            ({"notify_user_ids": [3, 0]}, "settings.issue_mirror.notify_user_ids.1"),
            ({"colour": "red"}, "settings.issue_mirror.colour"),
        ],
    )
    async def test_shape_errors_name_their_field(self, client, db_session, mirror, changes, path):
        integration = await connect(client, db_session, mirror, mirror_block={"enabled": False})
        resp = await _patch(client, mirror, integration, {"settings": {"issue_mirror": block(mirror, **changes)}})
        assert resp.status_code == 422
        assert error_fields(resp.json()) == [path]

    async def test_a_provider_without_issues_is_refused(self, client, db_session, mirror):
        body = await connect(client, db_session, mirror, provider="gitlab", expect=422)
        assert error_fields(body) == ["settings.issue_mirror.enabled"]

    async def test_a_tracker_without_a_default_status_is_refused(self, client, db_session, mirror):
        mirror.tracker.default_status_id = None
        await db_session.commit()
        body = await connect(client, db_session, mirror, expect=422)
        assert error_fields(body) == ["settings.issue_mirror.tracker_id"]

    async def test_a_person_who_cannot_see_the_issues_is_refused(self, client, db_session, mirror):
        outsider = UserFactory.build(login="ghm_outsider")
        db_session.add(outsider)
        await db_session.commit()
        body = await connect(
            client,
            db_session,
            mirror,
            mirror_block=block(mirror, notify_user_ids=[mirror.alice.id, outsider.id]),
            expect=422,
        )
        assert error_fields(body) == ["settings.issue_mirror.notify_user_ids.1"]

    async def test_an_assignee_git_cannot_assign_is_refused(self, client, db_session, mirror):
        outsider = UserFactory.build(login="ghm_far")
        db_session.add(outsider)
        await db_session.commit()
        body = await connect(
            client, db_session, mirror, mirror_block=block(mirror, assignee_id=outsider.id), expect=422
        )
        assert error_fields(body) == ["settings.issue_mirror.assignee_id"]

    async def test_choosing_private_needs_the_privacy_permission(self, client, db_session, mirror):
        role = (await db_session.execute(select(Role).where(Role.name == "Ghm Manager"))).scalar_one()
        role.permissions = [p for p in role.permissions if p != "set_issues_private"]
        await db_session.commit()
        from specivo.services.permission_service import clear_role_cache

        clear_role_cache(db_session)
        body = await connect(client, db_session, mirror, mirror_block=block(mirror, private=True), expect=422)
        assert error_fields(body) == ["settings.issue_mirror.private"]

    async def test_an_agent_whose_person_cannot_set_privacy_is_refused(self, client, db_session, mirror):
        # The person manages the project but may not set issue privacy; the agent may.
        person_role = Role(
            name="Ghm Setup", permissions=["view_issues", "add_issues", "manage_project"], issues_visibility="all"
        )
        manager_role = (await db_session.execute(select(Role).where(Role.name == "Ghm Manager"))).scalar_one()
        person = UserFactory.build(login="ghm_carol", email="carol@example.com")
        db_session.add_all([person_role, person])
        await db_session.flush()
        agent = ServiceAccountFactory.build(login="ghm_agent", status="active", works_for_id=person.id)
        db_session.add(agent)
        await db_session.flush()
        await support.grant(db_session, person, mirror.project, person_role)
        await support.grant(db_session, agent, mirror.project, manager_role)
        _key, raw = await ApiKeyService().create_key(db_session, agent.id, "ghm-agent", check_scope_access=False)
        await db_session.commit()
        clear_role_cache(db_session)
        as_agent = replace(mirror, headers={"Authorization": f"Bearer {raw}"})

        body = await connect(client, db_session, as_agent, mirror_block=block(mirror, private=True), expect=422)
        assert error_fields(body) == ["settings.issue_mirror.private"]
        # The tracker's own default needs no privacy permission: the same agent saves it.
        assert await connect(client, db_session, as_agent, mirror_block=block(mirror))

    async def test_audit_rows_for_on_and_changed(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        resp = await _patch(
            client, mirror, integration, {"settings": {"issue_mirror": block(mirror, notify_user_ids=[])}}
        )
        assert resp.status_code == 200, resp.text
        events = (
            await db_session.execute(
                select(SecurityAuditLog.event_type, SecurityAuditLog.details)
                .where(SecurityAuditLog.event_type.like("issue_mirror%"))
                .order_by(SecurityAuditLog.id)
            )
        ).all()
        assert [e for e, _ in events] == ["issue_mirror_enabled", "issue_mirror_settings_changed"]
        assert events[1][1]["notify_user_ids"] == []

    async def test_mirroring_never_set_reads_null(self, client, db_session, mirror):
        resp = await client.post(
            repositories_path(mirror.project),
            json={
                "provider": "github",
                "repo_full_name": "example-org/gadgets",
                "repo_url": "https://forge.example.com/example-org/gadgets",
            },
            headers=mirror.headers,
        )
        assert resp.status_code == 201, resp.text
        out = resp.json()
        assert out["settings"]["issue_mirror"] is None
        assert out["automation_role_id"] is None
        assert out["issue_mirror_status"] == {"last_issue": None, "last_failure": None, "waiting": 0, "dropped": 0}
        assert await _git_roles(db_session, mirror.project) == []


class TestGitMembership:
    async def test_each_switch_holds_its_own_role(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        assert await _git_roles(db_session, mirror.project) == ["issue_mirror"]

        resp = await _patch(
            client,
            mirror,
            integration,
            {"settings": {"merge_automation_enabled": True, "merge_status_id": mirror.status.id}},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["automation_role_id"] is not None
        assert sorted(await _git_roles(db_session, mirror.project)) == ["automation", "issue_mirror"]

        resp = await _patch(
            client,
            mirror,
            integration,
            {
                "settings": {
                    "merge_automation_enabled": True,
                    "merge_status_id": mirror.status.id,
                    "issue_mirror": {"enabled": False},
                }
            },
        )
        assert resp.status_code == 200, resp.text
        assert await _git_roles(db_session, mirror.project) == ["automation"]

        resp = await _patch(client, mirror, integration, {"settings": {"merge_automation_enabled": False}})
        assert resp.status_code == 200, resp.text
        assert await _git_roles(db_session, mirror.project) == []

    async def test_the_role_is_shown_while_only_mirroring_is_on(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        resp = await client.get(f"{repositories_path(mirror.project)}{integration.id}/", headers=mirror.headers)
        mirror_role = (await db_session.execute(select(Role).where(Role.system_key == "issue_mirror"))).scalar_one()
        assert resp.json()["automation_role_id"] == mirror_role.id

    async def test_the_members_api_refuses_the_mirror_role(self, client, db_session, mirror):
        mirror_role = (await db_session.execute(select(Role).where(Role.system_key == "issue_mirror"))).scalar_one()
        newcomer = UserFactory.build(login="ghm_newcomer")
        db_session.add(newcomer)
        await db_session.commit()
        resp = await client.post(
            f"/api/v1/projects/{mirror.project.key}/members/",
            json={"user_id": newcomer.id, "role_ids": [mirror_role.id]},
            headers=mirror.headers,
        )
        assert resp.status_code == 422, resp.text
        assert error_fields(resp.json()) == ["role_ids"]


class TestStatusAndReading:
    async def test_the_status_line_counts(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        resp = await post_issue(client, mirror, integration, issues_payload(number=9, issue_id=9))
        assert resp.status_code == 202
        status = (await mirror_status_for(db_session, [integration.id], mirror.manager))[integration.id]
        assert status.last_issue is not None and status.last_issue.key == "GHMIR-1"
        assert (status.waiting, status.dropped, status.last_failure) == (1, 0, None)

        listed = await client.get(repositories_path(mirror.project), headers=mirror.headers)
        (out,) = listed.json()
        assert out["issue_mirror_status"]["waiting"] == 1
        assert out["repository_private"] is False

    async def test_the_issue_answer_and_mcp_say_where_it_came_from(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        resp = await client.get("/api/v1/issues/GHMIR-1/", headers=mirror.headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["mirror"] == {
            "provider": "github",
            "host": "forge.example.com",
            "repo_full_name": "example-org/widgets",
            "number": 8,
            "url": "https://forge.example.com/example-org/widgets/issues/8",
            "reporter_login": "casey-example",
            "reporter_url": "https://forge.example.com/casey-example",
            "state": "linked",
            "differs": [],
        }
        from specivo.mcp.tools.issues import _show_issue

        text = await _show_issue(db_session, mirror.manager, "GHMIR-1")
        assert "Mirrored from: GitHub example-org/widgets#8" in text
        assert "an outside user, not a member of this instance" in text
        assert "Imported from" not in text


class TestNotifications:
    async def test_the_notify_list_and_the_assignee_hear_by_name(self, client, db_session, mirror, queued):
        # Agent activity off: being named still lets the row through.
        for person in (mirror.alice, mirror.bob):
            person.preferences = {**(person.preferences or {}), "notifications": {"agent_activity": "none"}}
        await db_session.commit()
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, assignee_id=mirror.bob.id))
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        rows = {r.user_id: (r.kind, r.reason) for r in (await db_session.execute(select(Notification))).scalars()}
        assert rows[mirror.alice.id] == ("new_issue", "mirrored")
        assert rows[mirror.bob.id] == ("assignment", "assigned")

    async def test_a_mention_in_the_outsiders_text_notifies_nobody(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
        payload = issues_payload(title="Ping @ghm_bob", body="cc @ghm_bob and @ghm_alice")
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await db_session.execute(select(Notification))).scalars().all() == []

        # An edit that drops the zero-width spaces does not turn them into new mentions.
        (issue,) = await mirrored_issues(db_session, mirror.project)
        await db_session.refresh(issue)
        resp = await client.patch(
            "/api/v1/issues/GHMIR-1/",
            json={"description": issue.description.replace("​", ""), "lock_version": issue.lock_version},
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text
        mentions = (
            (await db_session.execute(select(Notification).where(Notification.kind == "mention"))).scalars().all()
        )
        assert mentions == []

    async def test_the_mail_says_who_opened_it(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row = (
            await db_session.execute(select(Notification).where(Notification.user_id == mirror.alice.id))
        ).scalar_one()
        from specivo.services.notification_email import build_mails
        from specivo.services.notification_email_payload import build_payload

        built = await build_mails(db_session, [row])
        _address, _language, mail = built[row.id]
        payload = build_payload(mail)
        assert "Opened on GitHub by casey-example, not a member of this instance" in payload.body_text
        assert "Opened on GitHub by casey-example" in payload.body_html

    async def test_the_assignees_mail_says_who_opened_it_too(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, assignee_id=mirror.bob.id))
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row = (await db_session.execute(select(Notification).where(Notification.user_id == mirror.bob.id))).scalar_one()
        assert row.kind == "assignment"
        from specivo.services.notification_email import build_mails
        from specivo.services.notification_email_payload import build_payload

        built = await build_mails(db_session, [row])
        _address, _language, mail = built[row.id]
        assert "Opened on GitHub by casey-example, not a member of this instance" in build_payload(mail).body_text


class TestImages:
    async def test_the_images_of_a_mirrored_issue_are_recorded_for_copying(self, db_session, mirror, monkeypatch):
        async def _copy_mode(_session):
            return ExternalImagesPolicy(mode=ExternalImagesMode.COPY)

        monkeypatch.setattr(images, "read_policy", _copy_mode)
        body = "Look ![a](https://img.example.net/a.png) and ![b](https://img.example.net/b.png) twice ![a](https://img.example.net/a.png)"
        assert await images.queue_copies(db_session, body, integration_id=1) == 2
        from specivo.models.external_image_copy import ExternalImageCopy

        urls = (await db_session.execute(select(ExternalImageCopy.url).order_by(ExternalImageCopy.url))).scalars()
        assert list(urls) == ["https://img.example.net/a.png", "https://img.example.net/b.png"]

    async def test_nothing_is_recorded_outside_copy_mode(self, db_session, mirror):
        assert await images.queue_copies(db_session, "![a](https://img.example.net/a.png)", integration_id=1) == 0
