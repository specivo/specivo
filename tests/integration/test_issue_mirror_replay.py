"""The replay key at the hook endpoint, and ``scripts/replay_github_issues.py`` through that endpoint and the worker."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, update

from specivo.core.utils import utcnow
from specivo.models.notification import Notification
from specivo.models.repository import RepositoryDelivery, RepositoryIntegration
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.repository_hooks import process_delivery
from tests.fixtures.forge_hooks import REPO, commit, hook_path, issues_payload, push_payload, signed_headers
from tests.fixtures.replay_script import load_script, rest_issue, rest_repository
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import (
    Mirror,
    block,
    connect,
    deliver,
    login_headers,
    mirrored_issues,
    reload_expired,
    repositories_path,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued


def _key_path(world: Mirror, integration: RepositoryIntegration) -> str:
    return f"{repositories_path(world.project)}{integration.id}/replay-key/"


async def _make_key(client, world: Mirror, integration: RepositoryIntegration) -> str:
    resp = await client.post(_key_path(world, integration), headers=world.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["replay_key"]


async def _post(client, integration, key: str, payload: Any, *, event: str = "issues", delivery: str | None = None):
    body = json.dumps(payload).encode()
    headers = signed_headers("github", body, secret=key, event=event, delivery=delivery or str(uuid.uuid4()))
    return await client.post(hook_path(integration), content=body, headers=headers)


async def _deliveries(db) -> int:
    return await db.scalar(select(func.count()).select_from(RepositoryDelivery))


class TestTheKey:
    async def test_made_shown_once_replaced_and_removed(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        one = f"{repositories_path(mirror.project)}{integration.id}/"
        assert (await client.get(one, headers=mirror.headers)).json()["has_replay_key"] is False
        first = await _make_key(client, mirror, integration)
        await db_session.refresh(integration)
        assert first not in (integration.replay_key_encrypted or first)
        shown = await client.get(one, headers=mirror.headers)
        assert shown.json()["has_replay_key"] is True and first not in shown.text

        second = await _make_key(client, mirror, integration)
        assert (await _post(client, integration, first, issues_payload())).status_code == 401
        assert (await _post(client, integration, second, issues_payload())).status_code == 202

        for _ in range(2):
            resp = await client.delete(_key_path(mirror, integration), headers=mirror.headers)
            assert resp.status_code == 204
        assert (await _post(client, integration, second, issues_payload())).status_code == 401

        rows = await db_session.execute(
            select(SecurityAuditLog.event_type, SecurityAuditLog.details)
            .where(SecurityAuditLog.event_type.like("issue_replay_key%"))
            .order_by(SecurityAuditLog.id)
        )
        assert [tuple(row) for row in rows] == [
            ("issue_replay_key_created", {"replaced": False}),
            ("issue_replay_key_created", {"replaced": True}),
            ("issue_replay_key_removed", {}),
        ]

    async def test_needs_manage_project(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        reader = await login_headers(client, "ghm_alice")
        assert (await client.post(_key_path(mirror, integration), headers=reader)).status_code == 403
        assert (await client.delete(_key_path(mirror, integration), headers=reader)).status_code == 403

    async def test_only_for_a_provider_that_mirrors(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror, provider="gitea", mirror_block={"enabled": False})
        resp = await client.post(_key_path(mirror, integration), headers=mirror.headers)
        assert resp.status_code == 422, resp.text

    async def test_a_provider_change_takes_it_away(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror, mirror_block={"enabled": False})
        await _make_key(client, mirror, integration)
        resp = await client.patch(
            f"{repositories_path(mirror.project)}{integration.id}/", json={"provider": "gitea"}, headers=mirror.headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["has_replay_key"] is False


class TestWhatTheKeyIsGoodFor:
    @pytest.mark.parametrize(
        ("event", "payload"),
        [
            ("push", push_payload("github", [commit("a", "Fixes GHMIR-1")])),
            ("ping", {"zen": "x", "repository": {"id": 1, "full_name": REPO}}),
            ("issues", issues_payload(action="edited")),
            ("issues", issues_payload(action="deleted")),
            ("issues", {**issues_payload(), "comment": {"id": 1}}),
            ("issue_comment", {**issues_payload(action="created"), "comment": {"id": 1, "body": "x"}}),
            ("pull_request", issues_payload()),
            ("issues", ["opened"]),
        ],
    )
    async def test_nothing_but_a_new_issue(self, client, db_session, mirror, queued, event, payload):
        integration = await connect(client, db_session, mirror)
        key = await _make_key(client, mirror, integration)
        resp = await _post(client, integration, key, payload, event=event)
        assert resp.status_code == 401, resp.text
        assert queued == [] and await _deliveries(db_session) == 0

    async def test_says_nothing_about_the_repository_and_no_transfer(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        key = await _make_key(client, mirror, integration)
        payload = issues_payload(
            private=True,
            repo_updated_at="2030-01-01T00:00:00Z",
            changes={"old_issue": {"id": 1, "number": 1}, "old_repository": {"id": 2, "full_name": "acme/other"}},
        )
        assert (await _post(client, integration, key, payload)).status_code == 202
        await db_session.refresh(integration)
        assert integration.external_repo_id is None
        assert integration.external_repo_private is None
        assert integration.external_repo_named_at is None
        row = await db_session.scalar(select(RepositoryDelivery))
        assert set(row.payload) == {"action", "issue", "repository"}
        assert set(row.payload["repository"]) == {"id", "full_name", "private"}

    async def test_a_private_repository_cannot_be_called_public(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        key = await _make_key(client, mirror, integration)
        assert (await _post(client, integration, key, issues_payload(private=False))).status_code == 202
        row = await db_session.scalar(select(RepositoryDelivery))
        assert "private" not in row.payload["repository"]

    async def test_its_delivery_ids_never_meet_the_forges(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        key = await _make_key(client, mirror, integration)
        guid = str(uuid.uuid4())
        assert (await _post(client, integration, key, issues_payload(), delivery=guid)).status_code == 202
        push = push_payload("github", [commit("a", "Work")])
        secret = mirror.secrets[integration.id]
        resp = await _post(client, integration, secret, push, event="push", delivery=guid)
        assert resp.status_code == 202, resp.text

    async def test_waits_while_many_new_issues_wait(self, client, db_session, mirror, queued, monkeypatch):
        monkeypatch.setattr("specivo.services.issue_mirror.replay.ISSUE_REPLAY_WAITING_MAX", 2)
        integration = await connect(client, db_session, mirror)
        key = await _make_key(client, mirror, integration)
        for number in (1, 2):
            payload = issues_payload(number=number, issue_id=number)
            assert (await _post(client, integration, key, payload)).status_code == 202
        third = issues_payload(number=3, issue_id=3)
        resp = await _post(client, integration, key, third)
        assert (resp.status_code, resp.headers["Retry-After"]) == (429, "60")
        # GitHub's own webhook is not held up by that.
        assert (await _post(client, integration, mirror.secrets[integration.id], third)).status_code == 202

    async def test_another_name_renames_nothing(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(number=1, issue_id=1), queued)
        key = await _make_key(client, mirror, integration)
        payload = issues_payload(
            number=2, issue_id=2, repo="example-org/forged", repo_updated_at="2030-01-01T00:00:00Z"
        )
        assert (await _post(client, integration, key, payload)).status_code == 202
        await db_session.commit()
        await process_delivery(db_session, queued[-1])
        await db_session.commit()
        await db_session.refresh(integration)
        assert integration.reported_repo_name is None

    async def test_another_repository_is_ignored(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        key = await _make_key(client, mirror, integration)
        resp = await _post(client, integration, key, issues_payload(repo="example-org/other"))
        assert (resp.status_code, resp.json()["status"]) == (200, "ignored")

    async def test_the_secret_still_does_everything(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await _make_key(client, mirror, integration)
        secret = mirror.secrets[integration.id]
        payload = push_payload("github", [commit("a", "Work")])
        assert (await _post(client, integration, secret, payload, event="push")).status_code == 202


class Run:
    """The script against the real endpoint; GitHub's side is a list of issues."""

    def __init__(self, client, db, world: Mirror, integration, key: str, queued: list[int]) -> None:
        self.client, self.db, self.world, self.integration = client, db, world, integration
        self.key, self.queued = key, queued
        self.issues: list[dict[str, Any]] = [rest_issue(1), rest_issue(2), rest_issue(3)]
        self.script = load_script()
        #: Posts to Specivo before the network "breaks"; None for never.
        self.breaks_after: int | None = None

    async def __call__(self, *options: str) -> int:
        """One run of the script, then the worker for what it sent."""
        loop, posted, before = asyncio.get_running_loop(), 0, len(self.queued)
        answer = self.script.Answer

        async def post(headers, body):
            resp = await self.client.post(hook_path(self.integration), content=body, headers=headers)
            await self.db.commit()
            return answer(resp.status_code, resp.headers, resp.content)

        def http(url, headers, body=None):
            nonlocal posted
            if body is None:
                found = rest_repository() if url.endswith(REPO) else json.dumps(self.issues).encode()
                return answer(200, {}, found)
            if self.breaks_after is not None and posted >= self.breaks_after:
                raise ConnectionResetError
            posted += 1
            return asyncio.run_coroutine_threadsafe(post(dict(headers), body), loop).result(30)

        self.script.http = http
        env = {
            "SPECIVO_HOOK_URL": f"https://specivo.example.com{hook_path(self.integration)}",
            "SPECIVO_REPLAY_KEY": self.key,
        }
        code = await asyncio.to_thread(self.script.main, [REPO, *options], env, sleep=lambda _seconds: None)
        for row_id in self.queued[before:]:
            await process_delivery(self.db, row_id)
            await self.db.commit()
        await reload_expired(self.db)
        return code

    async def subjects(self) -> list[str]:
        return [issue.subject for issue in await mirrored_issues(self.db, self.world.project)]


@pytest.fixture
async def run(client, db_session, mirror, queued) -> Run:
    """The guide's quiet import: mirroring on, nobody to tell, nobody assigned."""
    integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
    key = await _make_key(client, mirror, integration)
    await db_session.commit()
    return Run(client, db_session, mirror, integration, key, queued)


class TestTheScript:
    async def test_creates_issues_opened_before_mirroring_and_tells_nobody(self, run, db_session, capsys):
        await db_session.refresh(run.integration)
        opened = run.script.datetime.strptime(run.issues[0]["created_at"], "%Y-%m-%dT%H:%M:%S%z")
        assert opened < run.integration.issue_mirror_since
        assert await run() == 0
        assert await run.subjects() == ["Problem 1", "Problem 2", "Problem 3"]
        assert await db_session.scalar(select(func.count()).select_from(Notification)) == 0
        assert run.key not in "".join(capsys.readouterr())

    async def test_a_second_run_creates_nothing(self, run):
        await run()
        assert await run() == 0
        # Also when Specivo has forgotten the first deliveries.
        assert await run("--label", "2") == 0
        assert len(await run.subjects()) == 3

    async def test_an_issue_the_webhook_brought_is_not_created_again(self, run, client, db_session, queued):
        first = run.issues[0]
        payload = issues_payload(issue_id=first["id"], number=first["number"], title=first["title"])
        await deliver(client, db_session, run.world, run.integration, payload, queued)
        assert await run() == 0
        assert await run.subjects() == ["Problem 1", "Problem 2", "Problem 3"]

    async def test_a_run_stopped_halfway_is_completed(self, run, capsys):
        run.breaks_after = 1
        assert await run() == 1
        assert await run.subjects() == ["Problem 1"]
        run.breaks_after = None
        assert await run() == 0
        assert "2 sent, 1 known already" in capsys.readouterr().out
        assert await run.subjects() == ["Problem 1", "Problem 2", "Problem 3"]

    async def test_a_failed_delivery_is_accepted_again(self, run, db_session):
        run.issues = run.issues[:1]
        await run("--max-new", "1")
        issue = (await mirrored_issues(db_session, run.world.project))[0]
        row = await db_session.scalar(select(RepositoryDelivery))
        await db_session.execute(
            update(RepositoryDelivery)
            .where(RepositoryDelivery.id == row.id)
            .values(status="failed", processed_at=utcnow())
        )
        await db_session.commit()
        assert await run() == 0
        await db_session.refresh(row)
        # Accepted and processed once more; the issue it made is not made twice.
        assert (row.status, row.delivery_id) == ("processed", f"replay-1-{run.issues[0]['id']}")
        assert [i.id for i in await mirrored_issues(db_session, run.world.project)] == [issue.id]

    async def test_mirroring_off_stops_it_after_one(self, run, client, db_session, capsys):
        resp = await client.patch(
            f"{repositories_path(run.world.project)}{run.integration.id}/",
            json={"settings": {"issue_mirror": block(run.world, enabled=False, notify_user_ids=[])}},
            headers=run.world.headers,
        )
        assert resp.status_code == 200, resp.text
        assert await run() == 1
        assert "ignored the issue" in capsys.readouterr().err
        assert await _deliveries(db_session) == 1
        resp = await client.patch(
            f"{repositories_path(run.world.project)}{run.integration.id}/",
            json={"settings": {"issue_mirror": block(run.world, notify_user_ids=[])}},
            headers=run.world.headers,
        )
        assert resp.status_code == 200, resp.text
        # The same label is enough.
        assert await run() == 0
        assert len(await run.subjects()) == 3
