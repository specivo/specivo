"""Mirroring GitHub issues end to end: the hook endpoint, the worker, deduplication, retries and the hourly limit."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError

from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.issue_source_ref import IssueSourceRef
from specivo.models.metadata_schema import MetadataSchema
from specivo.models.repository import RepositoryDelivery, RepositoryIntegration
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import budget, processing
from specivo.services.repository_delivery_retry import claim_due
from specivo.services.repository_hooks import process_delivery
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.user import UserFactory
from tests.fixtures.forge_hooks import REPO, commit, issues_payload, push_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import (
    block,
    connect,
    deliver,
    delivery_row,
    git_user,
    grant,
    mirrored_issues,
    post_issue,
    repositories_path,
)

# The shared fixtures.
mirror = support.mirror
queued = support.queued

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


class _DeadlockError(Exception):
    sqlstate = "40P01"


class _WorkerKilledError(BaseException):
    """A worker killed mid-try (out of memory, SIGKILL): nothing below it gets to record anything."""


async def _make_due(db, row_id: int) -> None:
    await db.execute(update(RepositoryDelivery).where(RepositoryDelivery.id == row_id).values(next_attempt_at=utcnow()))
    await db.commit()


def _deadlock() -> OperationalError:
    return OperationalError("UPDATE projects", {}, _DeadlockError("deadlock detected"))


class TestCreate:
    async def test_an_opened_issue_becomes_one_issue_written_by_git(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        result = await deliver(client, db_session, mirror, integration, issues_payload(), queued)

        assert result is not None and result.status == "processed", result
        (issue,) = await mirrored_issues(db_session, mirror.project)
        git = await git_user(db_session)
        assert (issue.author_id, issue.tracker_id, issue.status_id) == (git.id, mirror.tracker.id, mirror.status.id)
        assert issue.subject == "Login form loses the password field on resize"
        assert issue.description.startswith("When the window is narrower")
        assert issue.is_private is False
        link = (await db_session.execute(select(MirroredIssue))).scalar_one()
        assert (link.issue_id, link.external_number, link.reporter_login, link.link_state) == (
            issue.id,
            8,
            "casey-example",
            "linked",
        )
        assert link.external_url == "https://forge.example.com/example-org/widgets/issues/8"
        ref = (await db_session.execute(select(IssueSourceRef))).scalar_one()
        assert (ref.source_system, ref.ref) == ("github", "example-org/widgets#8")
        watchers = set(
            (await db_session.execute(select(Watcher.user_id).where(Watcher.issue_id == issue.id))).scalars()
        )
        assert watchers == {mirror.alice.id}
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.payload) == ("processed", "mirrored", None)
        assert f"Created {issue.display_key} from example-org/widgets#8." in (row.detail or "")

    async def test_the_same_delivery_twice_is_one_issue(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued, delivery="dup-1")
        again = await post_issue(client, mirror, integration, issues_payload(), delivery="dup-1")
        assert again.status_code == 200 and again.json()["status"] == "duplicate"
        # A redelivery under a new id is processed and finds the link.
        result = await deliver(client, db_session, mirror, integration, issues_payload(), queued, delivery="dup-2")
        assert result is not None and result.reason == "already_mirrored"
        assert len(await mirrored_issues(db_session, mirror.project)) == 1

    async def test_one_repository_in_two_projects_makes_one_issue_in_each(self, client, db_session, mirror, queued):
        first = await connect(client, db_session, mirror)
        second = await connect(client, db_session, mirror, mirror.other)
        await deliver(client, db_session, mirror, first, issues_payload(), queued)
        await deliver(client, db_session, mirror, second, issues_payload(), queued)
        assert len(await mirrored_issues(db_session, mirror.project)) == 1
        assert len(await mirrored_issues(db_session, mirror.other)) == 1

    async def test_a_deleted_issue_is_not_brought_back(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)
        await db_session.delete(issue)
        await db_session.commit()

        link = (await db_session.execute(select(MirroredIssue))).scalar_one()
        await db_session.refresh(link)
        assert (link.issue_id, link.link_state, link.reporter_login, link.external_url) == (
            None,
            "issue_deleted",
            None,
            None,
        )
        result = await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        assert result is not None and result.reason == "issue_deleted"
        assert await mirrored_issues(db_session, mirror.project) == []

    async def test_reconnecting_the_repository_makes_no_duplicate(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        resp = await client.delete(f"{repositories_path(mirror.project)}{integration.id}/", headers=mirror.headers)
        assert resp.status_code == 204
        again = await connect(client, db_session, mirror)
        result = await deliver(client, db_session, mirror, again, issues_payload(), queued)
        assert result is not None and result.reason == "already_mirrored"
        assert len(await mirrored_issues(db_session, mirror.project)) == 1

    async def test_a_blank_title_and_a_forged_link(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        payload = issues_payload(title="   \n ", body="", html_url="https://attacker.example.net/phish")
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)
        assert issue.subject == "GitHub issue #8"
        assert issue.description is None
        assert "did not match the repository" in (result.detail if result else "")
        link = (await db_session.execute(select(MirroredIssue))).scalar_one()
        assert link.external_url == "https://forge.example.com/example-org/widgets/issues/8"

    async def test_a_private_repository_into_a_public_project_makes_private_issues(
        self, client, db_session, mirror, queued
    ):
        mirror.project.is_public = True
        await db_session.commit()
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(private=True), queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)
        assert issue.is_private is True
        await db_session.refresh(integration)
        assert (integration.external_repo_private, integration.external_repo_id) == (True, "186853002")

    async def test_an_unassignable_default_assignee_leaves_the_issue_unassigned(
        self, client, db_session, mirror, queued
    ):
        integration = await connect(client, db_session, mirror, mirror_block=None)
        # The assignee leaves the project after the settings were saved.
        settings = dict(integration.settings)
        settings["issue_mirror"] = {**settings["issue_mirror"], "assignee_id": mirror.manager.id}
        integration.settings = settings
        await db_session.commit()
        from specivo.models.member import Member

        member = (
            await db_session.execute(
                select(Member).where(Member.user_id == mirror.manager.id, Member.project_id == mirror.project.id)
            )
        ).scalar_one()
        await db_session.delete(member)
        await db_session.commit()
        from specivo.services.permission_service import clear_role_cache

        clear_role_cache(db_session)
        result = await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)
        assert issue.assigned_to_id is None
        assert "left unassigned" in (result.detail if result else "")


class TestEndpoint:
    async def test_ignored_actions_do_not_spend_the_budget_or_keep_text(
        self, client, db_session, mirror, queued, monkeypatch
    ):
        spent: list[int] = []

        async def _spend(_request, _response, integration, _bucket):
            spent.append(integration.id)

        monkeypatch.setattr("specivo.hooks.router._spend_integration_budget", _spend)
        integration = await connect(client, db_session, mirror)
        resp = await post_issue(client, mirror, integration, issues_payload(action="pinned"))
        assert resp.status_code == 200 and resp.json()["status"] == "ignored"
        row = (await db_session.execute(select(RepositoryDelivery))).scalar_one()
        assert (row.status, row.reason, row.payload) == ("ignored", "action_not_mirrored", None)
        assert spent == [] and queued == []

        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202
        assert spent == [integration.id]

    async def test_mirroring_off_stores_nothing(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror, mirror_block={"enabled": False})
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 200 and resp.json()["status"] == "ignored"
        row = (await db_session.execute(select(RepositoryDelivery))).scalar_one()
        assert (row.reason, row.payload) == ("mirroring_off", None)

    async def test_another_repository_keeps_no_payload(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        resp = await post_issue(client, mirror, integration, issues_payload(repo="outsider/widgets"))
        assert resp.status_code == 200 and resp.json()["status"] == "ignored"
        row = (await db_session.execute(select(RepositoryDelivery))).scalar_one()
        assert row.payload is None

    async def test_another_repository_id_is_ignored_once_one_is_known(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        resp = await post_issue(client, mirror, integration, issues_payload(number=9, issue_id=99, repo_id=777))
        assert resp.status_code == 200 and resp.json()["status"] == "ignored"
        row = (
            await db_session.execute(select(RepositoryDelivery).order_by(RepositoryDelivery.id.desc()).limit(1))
        ).scalar_one()
        assert "repository id 777" in (row.detail or "") and row.payload is None


class TestRepositoryChange:
    async def test_a_waiting_delivery_of_the_old_repository_is_ignored(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202, resp.text
        # The address changes behind the service's back: processing checks again by itself.
        await db_session.execute(
            update(RepositoryIntegration)
            .where(RepositoryIntegration.id == integration.id)
            .values(
                repo_full_name="example-org/gadgets",
                repo_url="https://forge.example.com/example-org/gadgets",
                external_repo_id=None,
            )
        )
        await db_session.commit()
        await db_session.refresh(integration)
        result = await process_delivery(db_session, queued[-1])
        await db_session.commit()
        assert result is not None and (result.status, result.reason) == ("ignored", "other_repository")
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.payload) == ("ignored", "other_repository", None)
        assert await mirrored_issues(db_session, mirror.project) == []

    async def test_changing_the_address_ignores_waiting_deliveries(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202, resp.text
        waiting = queued[-1]
        resp = await client.patch(
            f"{repositories_path(mirror.project)}{integration.id}/",
            json={
                "repo_full_name": "example-org/gadgets",
                "repo_url": "https://forge.example.com/example-org/gadgets",
            },
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text
        row = await delivery_row(db_session, waiting)
        assert (row.status, row.reason, row.payload, row.next_attempt_at) == (
            "ignored",
            "other_repository",
            None,
            None,
        )
        assert await process_delivery(db_session, waiting) is None


class TestRetry:
    async def test_a_temporary_error_waits_then_succeeds(self, client, db_session, mirror, queued, monkeypatch):
        integration = await connect(client, db_session, mirror)
        real = processing._create_issue
        calls = {"n": 0}

        async def _flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _deadlock()
            return await real(*args, **kwargs)

        monkeypatch.setattr(processing, "_create_issue", _flaky)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.attempts) == ("accepted", "temporary_error", 1)
        assert row.next_attempt_at is not None and row.next_attempt_at > utcnow() + timedelta(seconds=30)
        assert await mirrored_issues(db_session, mirror.project) == []
        assert await db_session.scalar(select(func.count()).select_from(MirroredIssue)) == 0

        # Not due yet: a task of another attempt leaves it alone.
        assert await process_delivery(db_session, row.id, 3) is None
        await db_session.execute(
            update(RepositoryDelivery).where(RepositoryDelivery.id == row.id).values(next_attempt_at=utcnow())
        )
        await db_session.commit()
        claimed = await claim_due(db_session)
        await db_session.commit()
        assert claimed == [(row.id, 1)]
        result = await process_delivery(db_session, row.id, 1)
        await db_session.commit()
        assert result is not None and result.status == "processed"
        assert len(await mirrored_issues(db_session, mirror.project)) == 1

    async def test_a_permanent_error_is_not_retried_and_is_named(self, client, db_session, mirror, queued, monkeypatch):
        integration = await connect(client, db_session, mirror)

        async def _refused(*_args, **_kwargs):
            raise AppError(code="invalid_tracker", message="The tracker is gone", status_code=422)

        monkeypatch.setattr(processing, "_create_issue", _refused)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.next_attempt_at) == ("failed", "permanent_error", None)
        assert "AppError" in (row.detail or "") and "not retried" in (row.detail or "")

    async def test_a_tracker_gaining_required_fields_is_named_as_the_failure(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        # Set up while the tracker took mirrored issues; its metadata schema gains a required key later.
        db_session.add(
            MetadataSchema(
                project_id=mirror.project.id,
                tracker_id=mirror.tracker.id,
                content_type="issue",
                name="Ghm required team",
                schema_definition={"type": "object", "required": ["team"], "properties": {"team": {"type": "string"}}},
            )
        )
        await db_session.commit()

        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.next_attempt_at) == ("failed", "tracker_requires_metadata", None)
        assert "not retried" in (row.detail or "")
        assert await mirrored_issues(db_session, mirror.project) == []

        listed = await client.get(repositories_path(mirror.project), headers=mirror.headers)
        (out,) = listed.json()
        assert out["issue_mirror_status"]["last_failure"]["reason"] == "tracker_requires_metadata"

    async def test_after_five_attempts_a_row_fails(self, client, db_session, mirror, queued, monkeypatch):
        integration = await connect(client, db_session, mirror)

        async def _always(*_args, **_kwargs):
            raise _deadlock()

        monkeypatch.setattr(processing, "_create_issue", _always)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row_id = queued[-1]
        for attempt in range(1, 5):
            await db_session.execute(
                update(RepositoryDelivery).where(RepositoryDelivery.id == row_id).values(next_attempt_at=utcnow())
            )
            await db_session.commit()
            assert await claim_due(db_session) == [(row_id, attempt)]
            await db_session.commit()
            await process_delivery(db_session, row_id, attempt)
            await db_session.commit()
        row = await delivery_row(db_session, row_id)
        assert (row.status, row.reason, row.attempts, row.payload) == ("failed", "attempts_exhausted", 5, None)
        assert "Gave up after 5 attempts" in (row.detail or "")

    async def test_a_claim_of_a_used_up_row_fails_it(self, client, db_session, mirror):
        from tests.fixtures.forge_hooks import make_integration

        integration = await make_integration(db_session, mirror.project)
        row = RepositoryDelivery(
            integration_id=integration.id,
            provider="github",
            delivery_id="used-up",
            event="push",
            status="accepted",
            attempts=5,
            next_attempt_at=utcnow() - timedelta(minutes=1),
            detail="Processing failed: OperationalError.",
        )
        db_session.add(row)
        await db_session.commit()
        assert await claim_due(db_session) == []
        await db_session.commit()
        await db_session.refresh(row)
        assert (row.status, row.reason) == ("failed", "attempts_exhausted")

    async def test_claims_while_no_worker_runs_use_up_no_attempt(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202
        row_id = queued[-1]
        for _ in range(8):  # The sweeper queues it again and again; no task ever runs.
            await _make_due(db_session, row_id)
            assert await claim_due(db_session) == [(row_id, 0)]
            await db_session.commit()
        row = await delivery_row(db_session, row_id)
        assert (row.status, row.attempts) == ("accepted", 0)
        # The lease keeps a lagging sweeper off for at least the sweep age.
        assert row.next_attempt_at is not None and row.next_attempt_at > utcnow() + timedelta(seconds=290)
        assert await claim_due(db_session) == []
        await db_session.commit()

    async def test_a_stale_task_with_an_old_attempt_number_does_nothing(
        self, client, db_session, mirror, queued, monkeypatch
    ):
        integration = await connect(client, db_session, mirror)

        async def _always(*_args, **_kwargs):
            raise _deadlock()

        monkeypatch.setattr(processing, "_create_issue", _always)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row_id = queued[-1]
        # The first try failed and waits; a duplicate of the first task (attempt 0) comes late.
        assert await process_delivery(db_session, row_id, 0) is None
        assert await process_delivery(db_session, row_id) is None
        row = await delivery_row(db_session, row_id)
        assert (row.status, row.attempts) == ("accepted", 1)

    async def test_a_try_that_dies_still_counts_and_the_row_ends(self, client, db_session, mirror, queued, monkeypatch):
        integration = await connect(client, db_session, mirror)

        async def _killed(*_args, **_kwargs):
            raise _WorkerKilledError

        monkeypatch.setattr(processing, "_create_issue", _killed)
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202
        await db_session.commit()
        row_id = queued[-1]
        for attempt in range(5):
            # The worker dies mid-try: no failure is recorded, the session is thrown away.
            with pytest.raises(_WorkerKilledError):
                await process_delivery(db_session, row_id, attempt)
            await db_session.rollback()
            row = await delivery_row(db_session, row_id)
            assert (row.status, row.attempts) == ("accepted", attempt + 1)
            # The lease runs out; the sweeper takes it again.
            await _make_due(db_session, row_id)
            claimed = await claim_due(db_session)
            await db_session.commit()
            assert claimed == ([(row_id, attempt + 1)] if attempt < 4 else [])
        row = await delivery_row(db_session, row_id)
        assert (row.status, row.reason, row.attempts, row.payload) == ("failed", "attempts_exhausted", 5, None)

    # A late task of the fifth try (count 4) or the hook endpoint's first task (no count) reaches the row
    # after the lease ran out, before the sweeper fails it.
    @pytest.mark.parametrize("attempt", [4, None], ids=["task_of_the_last_try", "first_task"])
    async def test_a_task_reaching_a_used_up_row_starts_no_sixth_try(
        self, client, db_session, mirror, queued, monkeypatch, attempt
    ):
        integration = await connect(client, db_session, mirror)
        calls = {"n": 0}

        async def _counted(*_args, **_kwargs):
            calls["n"] += 1
            raise _WorkerKilledError

        monkeypatch.setattr(processing, "_create_issue", _counted)
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202
        row_id = queued[-1]
        # The fifth try killed its worker and left no detail; its lease has run out.
        await db_session.execute(
            update(RepositoryDelivery)
            .where(RepositoryDelivery.id == row_id)
            .values(attempts=5, next_attempt_at=utcnow() - timedelta(minutes=1), detail=None)
        )
        await db_session.commit()

        result = await process_delivery(db_session, row_id, attempt)
        await db_session.commit()

        assert result is not None and (result.status, result.reason) == ("failed", "attempts_exhausted")
        assert calls["n"] == 0
        row = await delivery_row(db_session, row_id)
        assert (row.status, row.reason, row.attempts, row.payload, row.next_attempt_at) == (
            "failed",
            "attempts_exhausted",
            5,
            None,
            None,
        )
        assert row.detail == retry.GAVE_UP_PREFIX
        assert await mirrored_issues(db_session, mirror.project) == []

    async def test_a_failure_that_cannot_be_classified_is_still_recorded(
        self, client, db_session, mirror, queued, monkeypatch
    ):
        integration = await connect(client, db_session, mirror)

        async def _always(*_args, **_kwargs):
            raise _deadlock()

        def _broken(_exc):
            raise TypeError("classify is broken")

        monkeypatch.setattr(processing, "_create_issue", _always)
        monkeypatch.setattr(retry, "classify", _broken)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.attempts, row.payload) == ("failed", "permanent_error", 1, None)

    async def test_a_lost_push_is_swept_while_issues_wait_for_the_hour(self, client, db_session, mirror):
        from tests.fixtures.forge_hooks import make_integration

        integration = await make_integration(db_session, mirror.project)
        now = utcnow()
        lost = RepositoryDelivery(
            integration_id=integration.id,
            provider="github",
            delivery_id="lost-push",
            event="push",
            status="accepted",
            payload=push_payload("github", [commit("lost", "No refs")]),
            received_at=now - timedelta(minutes=10),
            next_attempt_at=now - timedelta(minutes=5),
        )
        waiting = RepositoryDelivery(
            integration_id=integration.id,
            provider="github",
            delivery_id="waiting-issue",
            event="issues",
            status="accepted",
            payload=issues_payload(),
            received_at=now - timedelta(minutes=10),
            next_attempt_at=now + timedelta(minutes=40),
            reason="hourly_limit",
        )
        db_session.add_all([lost, waiting])
        await db_session.commit()
        assert await claim_due(db_session) == [(lost.id, 0)]


class TestHourlyLimit:
    async def test_over_the_limit_a_delivery_waits_and_is_mirrored_later(
        self, client, db_session, mirror, queued, monkeypatch
    ):
        integration = await connect(client, db_session, mirror)
        until = utcnow() + timedelta(minutes=30)

        async def _spent(_integration_id):
            raise retry.DeliveryDeferred(until, "The hourly limit of 60 mirrored issues is reached.")

        monkeypatch.setattr(processing, "_spend_budget", _spent)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.attempts) == ("accepted", "hourly_limit", 0)
        assert abs((row.next_attempt_at - until).total_seconds()) < 1
        assert row.payload is not None
        assert await db_session.scalar(select(func.count()).select_from(MirroredIssue)) == 0

        monkeypatch.undo()
        await db_session.execute(
            update(RepositoryDelivery).where(RepositoryDelivery.id == row.id).values(next_attempt_at=utcnow())
        )
        await db_session.commit()
        assert await claim_due(db_session) == [(row.id, 0)]
        await db_session.commit()
        await process_delivery(db_session, row.id, 0)
        await db_session.commit()
        assert len(await mirrored_issues(db_session, mirror.project)) == 1

    async def test_past_the_backlog_a_delivery_is_dropped_without_payload(
        self, client, db_session, mirror, queued, monkeypatch
    ):
        integration = await connect(client, db_session, mirror)
        monkeypatch.setattr(budget, "ISSUE_MIRROR_BACKLOG_MAX", 1)

        async def _spent(_integration_id):
            raise retry.DeliveryDeferred(utcnow() + timedelta(minutes=30), "Hourly limit.")

        monkeypatch.setattr(processing, "_spend_budget", _spent)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        first = await delivery_row(db_session, queued[-1])
        assert first.status == "accepted"
        later = issues_payload(number=9, issue_id=9)
        await deliver(client, db_session, mirror, integration, later, queued, delivery="ghm-backlog-9")
        second = await delivery_row(db_session, queued[-1])
        assert (second.status, second.reason, second.payload) == ("ignored", "backlog_full", None)

        # Dropped unjudged, so a redelivery from the forge is taken in again.
        async def _free(_integration_id):
            return None

        monkeypatch.setattr(budget, "ISSUE_MIRROR_BACKLOG_MAX", 50)
        monkeypatch.setattr(processing, "_spend_budget", _free)
        result = await deliver(client, db_session, mirror, integration, later, queued, delivery="ghm-backlog-9")
        assert queued[-1] == second.id
        assert result is not None and result.status == "processed"

    async def test_a_redelivery_after_mirroring_was_off_is_taken_in(self, client, db_session, mirror, queued):
        integration = await connect(
            client, db_session, mirror, mirror_block={"enabled": False, "tracker_id": mirror.tracker.id}
        )
        resp = await post_issue(client, mirror, integration, issues_payload(), delivery="ghm-off-1")
        assert resp.status_code in (200, 202), resp.text
        await db_session.commit()
        first = (
            await db_session.execute(select(RepositoryDelivery).where(RepositoryDelivery.delivery_id == "ghm-off-1"))
        ).scalar_one()
        assert (first.status, first.reason) == ("ignored", "mirroring_off")
        resp = await client.patch(
            f"{repositories_path(mirror.project)}{integration.id}/",
            json={"settings": {"issue_mirror": block(mirror)}},
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text
        await db_session.refresh(integration)
        result = await deliver(client, db_session, mirror, integration, issues_payload(), queued, delivery="ghm-off-1")
        assert result is not None and result.status == "processed"
        assert len(await mirrored_issues(db_session, mirror.project)) == 1

    async def test_a_try_that_rolls_back_takes_back_its_budget(self, client, db_session, mirror, queued, monkeypatch):
        from specivo.core.config import get_settings
        from specivo.core.redis import get_redis

        monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
        integration = await connect(client, db_session, mirror)
        key = f"rl:{processing.BUDGET_PREFIX}:{integration.id}"
        redis = await get_redis()
        await redis.delete(key)

        async def _fails(*_args, **_kwargs):
            raise _deadlock()

        monkeypatch.setattr(processing, "_create_issue", _fails)
        await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        assert await redis.zcard(key) == 0
        monkeypatch.undo()
        monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
        await _make_due(db_session, queued[-1])
        await process_delivery(db_session, queued[-1], 1)
        await db_session.commit()
        assert await redis.zcard(key) == 1
        await redis.delete(key)

    @pytest.mark.parametrize("off", ["limits", "valkey"])
    async def test_without_limits_or_valkey_the_issue_goes_through(
        self, client, db_session, mirror, queued, monkeypatch, off
    ):
        from specivo.core.config import get_settings

        if off == "limits":
            monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)
        else:
            from redis.exceptions import ConnectionError as RedisConnectionError

            async def _down():
                raise RedisConnectionError("Valkey is down")

            monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
        integration = await connect(client, db_session, mirror)
        if off == "valkey":
            # After the login: token checks need Valkey; the hook and the budget let the issue through without it.
            monkeypatch.setattr("specivo.core.redis.get_redis", _down)
        result = await deliver(client, db_session, mirror, integration, issues_payload(), queued)
        assert result is not None and result.status == "processed"

    async def test_turning_mirroring_off_drops_waiting_deliveries(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202
        resp = await client.patch(
            f"{repositories_path(mirror.project)}{integration.id}/",
            json={"settings": {"issue_mirror": {"enabled": False}}},
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text
        await db_session.refresh(integration)
        result = await process_delivery(db_session, queued[-1])
        await db_session.commit()
        assert result is not None and result.reason == "mirroring_off"
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.payload) == ("ignored", None)

        from specivo.models.security_audit import SecurityAuditLog

        audit = (
            await db_session.execute(
                select(SecurityAuditLog).where(SecurityAuditLog.event_type == "issue_mirror_disabled")
            )
        ).scalar_one()
        assert audit.details == {"waiting_at_turn_off": 1}


class TestQueries:
    """Statements per mirrored issue: fixed whatever the notify list, and little over a plain create."""

    _STATEMENTS = 44
    # Over a plain create: the delivery row (lock, the committed start, the lock again, the result: 4),
    # lock_timeout (1), $git and its roles (2), the link (claim, issue id, source ref: 3), the assignee
    # check (1), the notify list as watchers (visibility: 3, insert: 1).
    _OVER_CREATE = 15

    async def _people(self, db, mirror, count: int) -> list[int]:
        ids = [mirror.alice.id]
        for n in range(count - 1):
            person = UserFactory.build(login=f"ghm_reader{n}", email=f"reader{n}@example.com")
            db.add(person)
            await db.flush()
            await grant(db, person, mirror.project, mirror.reader_role)
        await db.commit()
        rows = await db.execute(select(User.id).where(User.login.like("ghm_reader%")))
        return ids + list(rows.scalars())

    @pytest.mark.usefixtures("pinned_lookup_cache")
    @pytest.mark.parametrize("people", [1, 5])
    async def test_mirroring_an_issue_runs_a_fixed_number_of_statements(
        self, client, db_session, mirror, queued, people
    ):
        notify = await self._people(db_session, mirror, people)
        chosen = block(mirror, notify_user_ids=notify, assignee_id=mirror.bob.id)
        integration = await connect(client, db_session, mirror, mirror_block=chosen)
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202
        await db_session.commit()
        with recorded_statements(db_session) as statements:
            result = await process_delivery(db_session, queued[-1])
        await db_session.commit()
        assert result is not None and result.status == "processed"
        assert len(statements) == self._STATEMENTS, f"{len(statements)}\n" + "\n".join(statements)

    @pytest.mark.usefixtures("queued")
    async def test_the_hook_answers_an_issue_with_the_statements_of_a_push(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        counts = []
        push = push_payload("github", [commit("a", "No refs")])
        for event, payload in (("push", push), ("issues", issues_payload())):
            await db_session.commit()
            db_session.expire_all()
            await db_session.refresh(integration)
            with recorded_statements(db_session) as statements:
                resp = await post_issue(client, mirror, integration, payload, event=event)
            assert resp.status_code == 202, resp.text
            counts.append(len(statements))
        # The integration, the delivery row, the integration's facts.
        assert counts == [3, 3]

    @pytest.mark.usefixtures("pinned_lookup_cache")
    async def test_mirroring_costs_little_over_a_plain_create(self, client, db_session, mirror, queued):
        from specivo.schemas.issue import IssueCreate
        from specivo.services.issue_service import CreateChecks, IssueService

        git = await git_user(db_session)
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, assignee_id=mirror.bob.id))
        await db_session.refresh(mirror.project)
        data = IssueCreate(
            project_key=mirror.project.key,
            tracker_id=mirror.tracker.id,
            subject="A plain issue",
            description="Created directly.",
            assigned_to_id=mirror.bob.id,
        )
        with recorded_statements(db_session) as plain:
            await IssueService().create(
                db_session,
                mirror.project,
                data,
                git,
                checks=CreateChecks(privacy_permission=False, assignee=False, workflow=False),
                watch_author=False,
                notify_user_ids=[mirror.alice.id, mirror.bob.id],
            )
        await db_session.commit()
        resp = await post_issue(client, mirror, integration, issues_payload())
        assert resp.status_code == 202
        await db_session.commit()
        with recorded_statements(db_session) as mirrored:
            result = await process_delivery(db_session, queued[-1])
        await db_session.commit()
        assert result is not None and result.status == "processed"
        assert len(mirrored) - len(plain) <= self._OVER_CREATE, f"{len(mirrored)} vs {len(plain)}\n" + "\n".join(
            mirrored
        )


class TestAddressChange:
    """A changed address ends waiting deliveries that would now be read as another repository's."""

    async def _waiting(self, db, integration) -> tuple[int, int]:
        now = utcnow()
        rows = [
            RepositoryDelivery(
                integration_id=integration.id,
                provider="github",
                delivery_id=f"waiting-{event}",
                event=event,
                status="accepted",
                payload=issues_payload() if event == "issues" else push_payload("github", [commit("w", "No refs")]),
                received_at=now,
                next_attempt_at=now + timedelta(minutes=30),
            )
            for event in ("push", "issues")
        ]
        db.add_all(rows)
        await db.commit()
        return rows[0].id, rows[1].id

    async def _change(self, client, mirror, integration, body):
        resp = await client.patch(
            f"{repositories_path(mirror.project)}{integration.id}/", json=body, headers=mirror.headers
        )
        assert resp.status_code == 200, resp.text

    async def test_a_new_url_for_the_same_repository_ends_only_waiting_issues(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        push_id, issues_id = await self._waiting(db_session, integration)
        owner, name = REPO.split("/")
        await self._change(
            client,
            mirror,
            integration,
            {
                "repo_full_name": f"{owner.upper()}/{name}",
                "repo_url": f"https://git.example.org/{owner.upper()}/{name}",
            },
        )
        db_session.expire_all()
        push, issues = await delivery_row(db_session, push_id), await delivery_row(db_session, issues_id)
        assert push.status == "accepted" and push.payload is not None
        assert (issues.status, issues.payload) == ("ignored", None)

    async def test_another_repository_ends_every_waiting_delivery(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        push_id, issues_id = await self._waiting(db_session, integration)
        await self._change(
            client,
            mirror,
            integration,
            {"repo_full_name": "example-org/elsewhere", "repo_url": "https://forge.example.com/example-org/elsewhere"},
        )
        db_session.expire_all()
        for row_id in (push_id, issues_id):
            row = await delivery_row(db_session, row_id)
            assert (row.status, row.payload) == ("ignored", None)

    async def test_rotating_the_secret_forgets_the_verified_repository(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        integration_id = integration.id
        await db_session.execute(
            update(RepositoryIntegration)
            .where(RepositoryIntegration.id == integration_id)
            .values(external_repo_id="123")
        )
        await db_session.commit()
        resp = await client.post(
            f"{repositories_path(mirror.project)}{integration_id}/rotate-secret/", headers=mirror.headers
        )
        assert resp.status_code == 200, resp.text
        db_session.expire_all()
        stored = await db_session.scalar(
            select(RepositoryIntegration.external_repo_id).where(RepositoryIntegration.id == integration_id)
        )
        assert stored is None
