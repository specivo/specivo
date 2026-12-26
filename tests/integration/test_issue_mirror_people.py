"""Who a mirror block may name: people the saver sees, a notify list that can see the issues, a usable tracker."""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from specivo.models.metadata_schema import MetadataSchema
from specivo.models.repository import RepositoryIntegration
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.issue_mirror.page_data import page_data
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, connect, errors, repositories_path

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# The shared fixtures.
mirror = support.mirror
queued = support.queued


def _refusal(body) -> tuple[str, dict]:
    (error,) = errors(body)
    assert error["code"] == "validation_error"
    return error["field"], error["details"]


async def _person(db, world, login: str, role: Role | None = None, *, project=None):
    person = UserFactory.build(login=login, email=f"{login}@example.com")
    db.add(person)
    await db.flush()
    if role is not None:
        await support.grant(db, person, project or world.project, role)
    await db.commit()
    clear_role_cache(db)
    return person


async def _patch(client, world, integration, mirror_block):
    return await client.patch(
        f"{repositories_path(world.project)}{integration.id}/",
        json={"settings": {"issue_mirror": mirror_block}},
        headers=world.headers,
    )


class TestPrivateIssues:
    async def test_a_person_without_the_permission_is_refused(self, client, db_session, mirror):
        body = await connect(client, db_session, mirror, mirror_block=block(mirror, private=True), expect=422)
        assert _refusal(body) == (
            "settings.issue_mirror.notify_user_ids.0",
            {"reason": "cannot_see_private_issues", "user_id": mirror.alice.id},
        )

    async def test_a_holder_of_view_private_issues_passes(self, client, db_session, mirror):
        holder_role = Role(
            name="Ghm Private reader", permissions=["view_issues", "view_private_issues"], issues_visibility="all"
        )
        db_session.add(holder_role)
        await db_session.flush()
        holder = await _person(db_session, mirror, "ghm_holder", holder_role)
        integration = await connect(
            client, db_session, mirror, mirror_block=block(mirror, private=True, notify_user_ids=[holder.id])
        )
        assert integration.settings["issue_mirror"]["notify_user_ids"] == [holder.id]

    async def test_the_default_assignee_counts_as_an_owner(self, client, db_session, mirror):
        chosen = block(mirror, private=True, assignee_id=mirror.bob.id, notify_user_ids=[mirror.bob.id])
        integration = await connect(client, db_session, mirror, mirror_block=chosen)
        assert integration.settings["issue_mirror"]["assignee_id"] == mirror.bob.id

    async def test_forced_private_issues_refuse_a_person_without_the_permission(self, client, db_session, mirror):
        mirror.project.is_public = True
        await db_session.commit()
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
        # A delivery has shown the repository to be private: issues into the public project are forced private.
        await db_session.execute(
            update(RepositoryIntegration)
            .where(RepositoryIntegration.id == integration.id)
            .values(external_repo_private=True)
        )
        await db_session.commit()
        resp = await _patch(client, mirror, integration, block(mirror))
        assert resp.status_code == 422, resp.text
        assert _refusal(resp.json())[1] == {"reason": "cannot_see_private_issues", "user_id": mirror.alice.id}


class TestNotifyList:
    async def test_a_service_account_is_not_a_person(self, client, db_session, mirror):
        agent = ServiceAccountFactory.build(login="ghm_bot", status="active")
        db_session.add(agent)
        await db_session.flush()
        await support.grant(db_session, agent, mirror.project, mirror.reader_role)
        await db_session.commit()
        body = await connect(
            client,
            db_session,
            mirror,
            mirror_block=block(mirror, notify_user_ids=[mirror.alice.id, agent.id]),
            expect=422,
        )
        assert _refusal(body) == (
            "settings.issue_mirror.notify_user_ids.1",
            {"reason": "not_a_person", "user_id": agent.id},
        )

    async def test_a_person_of_another_project_cannot_see_the_issues(self, client, db_session, mirror):
        elsewhere = await _person(db_session, mirror, "ghm_elsewhere", mirror.reader_role, project=mirror.other)
        body = await connect(
            client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[elsewhere.id]), expect=422
        )
        assert _refusal(body) == (
            "settings.issue_mirror.notify_user_ids.0",
            {"reason": "cannot_see_issues", "user_id": elsewhere.id},
        )


class TestNamedPeople:
    async def _narrow_manager(self, db_session):
        manager_role = (await db_session.execute(select(Role).where(Role.name == "Ghm Manager"))).scalar_one()
        manager_role.users_visibility = "members_of_visible_projects"
        await db_session.commit()
        clear_role_cache(db_session)

    async def test_someone_the_saver_cannot_see_is_refused_while_off(self, client, db_session, mirror):
        await self._narrow_manager(db_session)
        stranger = await _person(db_session, mirror, "ghm_stranger")
        off = {"enabled": False, "tracker_id": mirror.tracker.id, "notify_user_ids": [stranger.id]}
        body = await connect(client, db_session, mirror, mirror_block=off, expect=422)
        assert _refusal(body) == (
            "settings.issue_mirror.notify_user_ids.0",
            {"reason": "unknown_person", "user_id": stranger.id},
        )

    async def test_the_page_lists_only_people_the_viewer_sees(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        await self._narrow_manager(db_session)
        stranger = await _person(db_session, mirror, "ghm_hidden")
        stored = {
            **integration.settings,
            "issue_mirror": {**block(mirror), "notify_user_ids": [mirror.alice.id, stranger.id]},
        }
        await db_session.execute(
            update(RepositoryIntegration).where(RepositoryIntegration.id == integration.id).values(settings=stored)
        )
        await db_session.commit()
        await db_session.refresh(integration)
        data = await page_data(db_session, [integration], mirror.manager)
        assert set(data["issue_mirror_people"]) == {str(mirror.alice.id)}


class TestTracker:
    async def test_a_tracker_whose_metadata_has_required_keys_is_refused(self, client, db_session, mirror):
        db_session.add(
            MetadataSchema(
                project_id=mirror.project.id,
                tracker_id=mirror.tracker.id,
                content_type="issue",
                name="Ghm team",
                schema_definition={"type": "object", "required": ["team"], "properties": {"team": {"type": "string"}}},
            )
        )
        await db_session.commit()
        body = await connect(client, db_session, mirror, expect=422)
        assert _refusal(body) == ("settings.issue_mirror.tracker_id", {"reason": "tracker_requires_metadata"})


class TestDelete:
    async def test_deleting_a_mirroring_integration_writes_the_disabled_row(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        integration_id = integration.id
        resp = await client.delete(f"{repositories_path(mirror.project)}{integration_id}/", headers=mirror.headers)
        assert resp.status_code == 204, resp.text
        rows = (
            await db_session.execute(
                select(SecurityAuditLog.details).where(
                    SecurityAuditLog.event_type == "issue_mirror_disabled",
                    SecurityAuditLog.resource_id == integration_id,
                )
            )
        ).scalars()
        assert list(rows) == [{"waiting_at_turn_off": 0, "integration_deleted": True}]
