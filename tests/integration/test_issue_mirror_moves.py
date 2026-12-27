"""A mirrored GitHub issue transferred to another repository, and a connected repository renamed."""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from sqlalchemy import func, select

from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.issue_source_ref import IssueSourceRef
from specivo.services.issue_mirror.links import mirror_link_for_issue
from tests.fixtures.forge_hooks import REPO
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, connect, deliver, mirrored_issues, post_issue
from tests.integration.test_issue_mirror_updates import FIRST_TITLE, change, comments, connect_early, the_issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

REPO_ID = 186853002
NEW_REPO = "example-org/gadgets"
NEW_REPO_ID = 555


def transferred(
    minute: int = 2, *, old: int = 1, new: int = 501, private: bool = False, **values: Any
) -> dict[str, Any]:
    changes = {
        "new_issue": {"id": new, "number": new - 500},
        "new_repository": {"id": NEW_REPO_ID, "full_name": NEW_REPO, "private": private},
    }
    return change("transferred", minute, issue_id=old, number=old, changes=changes, **values)


def arrived(minute: int = 3, *, old: int = 1, new: int = 501, **values: Any) -> dict[str, Any]:
    changes = {
        "old_issue": {"id": old, "number": old},
        "old_repository": {"id": REPO_ID, "full_name": REPO, "private": False},
    }
    return change(
        "opened",
        minute,
        issue_id=new,
        number=new - 500,
        repo=NEW_REPO,
        repo_id=NEW_REPO_ID,
        changes=changes,
        **values,
    )


async def refs(db, issue: Issue) -> list[tuple[str, bool]]:
    rows = await db.execute(
        select(IssueSourceRef.ref, IssueSourceRef.is_primary)
        .where(IssueSourceRef.issue_id == issue.id)
        .order_by(IssueSourceRef.is_primary.desc(), IssueSourceRef.id)
    )
    return [(row.ref, row.is_primary) for row in rows]


async def link_of(db, issue: Issue) -> MirroredIssue:
    stmt = select(MirroredIssue).where(MirroredIssue.issue_id == issue.id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


class TestTransfer:
    async def test_every_order_moves_the_link_once(self, client, db_session, mirror, queued):
        quiet = block(mirror, notify_user_ids=[])
        old = await connect_early(client, db_session, mirror, mirror_block=quiet)
        new = await connect_early(client, db_session, mirror, mirror_block=quiet, repo=NEW_REPO)
        for n, order in enumerate(itertools.permutations(range(4)), start=1):
            title = {"title": "Second title"}
            events = [
                (old, change("opened", 0, issue_id=n, number=n)),
                (old, change("edited", 1, issue_id=n, number=n, **title)),
                (old, transferred(old=n, new=500 + n, **title)),
                (new, arrived(old=n, new=500 + n, **title)),
            ]
            for index in order:
                integration, payload = events[index]
                await deliver(client, db_session, mirror, integration, payload, queued)
            await support.settle(db_session)
            issues = await mirrored_issues(db_session, mirror.project)
            assert len(issues) == n, order
            await db_session.refresh(issues[-1])
            link = await link_of(db_session, issues[-1])
            assert (issues[-1].subject, link.link_state, link.integration_id) == ("Second title", "linked", new.id), (
                order
            )
            assert (link.external_id, link.repo_full_name, link.external_number) == (str(500 + n), NEW_REPO, n), order
        # Each issue left one row behind under its old id.
        assert await db_session.scalar(select(func.count()).select_from(MirroredIssue)) == 48

    @pytest.mark.parametrize("target", ["never_connected", "disconnected"])
    async def test_late_events_of_the_old_repository_leave_the_new_address(
        self, client, db_session, mirror, queued, target
    ):
        quiet = block(mirror, notify_user_ids=[])
        old = await connect_early(client, db_session, mirror, mirror_block=quiet)
        new = None
        if target == "disconnected":
            new = await connect(client, db_session, mirror, mirror_block=quiet, repo=NEW_REPO)
        await deliver(client, db_session, mirror, old, change("edited", 1, issue_id=1, number=1), queued)
        await deliver(client, db_session, mirror, old, transferred(new=542, state="closed"), queued)
        if new is not None:
            path = f"{support.repositories_path(mirror.project)}{new.id}/"
            assert (await client.delete(path, headers=mirror.headers)).status_code == 204
            db_session.expunge(new)
        for payload in (
            change("opened", 0, issue_id=1, number=1),
            change("closed", 2, issue_id=1, number=1, state="closed"),
        ):
            await deliver(client, db_session, mirror, old, payload, queued)
        issue = await the_issue(db_session, mirror)
        row = await link_of(db_session, issue)
        assert (row.external_id, row.repo_full_name, row.external_number) == ("542", NEW_REPO, 42)
        assert row.external_url == f"https://forge.example.com/{NEW_REPO}/issues/42"
        assert row.external_state == "closed"
        assert (await refs(db_session, issue))[0] == (f"{NEW_REPO}#42", True)

    async def test_one_repository_cannot_change_the_issues_of_another(self, client, db_session, mirror, queued):
        first = await connect(client, db_session, mirror)
        second = await connect_early(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
        for action in ("edited", "closed", "deleted", "transferred"):
            forged = change(action, 50, issue_id=1, number=1, title="Forged", repo=NEW_REPO, repo_id=NEW_REPO_ID)
            result = await deliver(client, db_session, mirror, second, forged, queued)
            assert result is not None and (result.status, result.reason) == ("ignored", "other_repository")
        issue = await the_issue(db_session, mirror)
        row = await link_of(db_session, issue)
        assert (issue.subject, row.link_state, row.integration_id) == (FIRST_TITLE, "linked", first.id)
        # A made-up origin takes no link away either: the issue it opens is one of its own.
        payload = arrived()
        payload["changes"]["old_repository"]["id"] = 999
        await deliver(client, db_session, mirror, second, payload, queued)
        assert len(await mirrored_issues(db_session, mirror.project)) == 2
        assert (await link_of(db_session, issue)).integration_id == first.id

    async def test_the_moved_issue_is_followed_in_the_new_repository(self, client, db_session, mirror, queued):
        old = await connect(client, db_session, mirror)
        new = await connect(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, old, change("opened", 0, issue_id=1, number=1), queued)
        await deliver(client, db_session, mirror, old, transferred(new=509), queued)
        issue = await the_issue(db_session, mirror)
        assert await refs(db_session, issue) == [(f"{NEW_REPO}#9", True), (f"{REPO}#1", False)]
        [note] = await comments(db_session, issue)
        assert f"[{NEW_REPO}#9](https://forge.example.com/{NEW_REPO}/issues/9)" in note
        payload = change("edited", 5, issue_id=509, number=9, repo=NEW_REPO, repo_id=NEW_REPO_ID, title="From there")
        await deliver(client, db_session, mirror, new, payload, queued)
        assert (await the_issue(db_session, mirror)).subject == "From there"
        # GitHub's deletion from the old repository is not a deletion of the issue.
        await deliver(client, db_session, mirror, old, change("deleted", 6, issue_id=1, number=1), queued)
        assert (await link_of(db_session, issue)).link_state == "linked"

    async def test_a_public_repository_connected_later_takes_the_link_over(self, client, db_session, mirror, queued):
        old = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, old, change("opened", 0, issue_id=1, number=1), queued)
        await deliver(client, db_session, mirror, old, transferred(), queued)
        issue = await the_issue(db_session, mirror)
        link = await mirror_link_for_issue(db_session, issue)
        assert link is not None and (link.state, link.ref) == ("transferred", f"{NEW_REPO}#1")
        new = await connect(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, new, arrived(), queued)
        row = await link_of(db_session, await the_issue(db_session, mirror))
        assert (row.link_state, row.integration_id) == ("linked", new.id)

    @pytest.mark.parametrize("changes", [None, {"new_repository": "x", "new_issue": 3}])
    async def test_a_transfer_that_does_not_say_where_marks_the_link(self, client, db_session, mirror, queued, changes):
        old = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, old, change("opened", 0, issue_id=1, number=1), queued)
        for _ in range(2):
            payload = change("transferred", 1, issue_id=1, number=1, changes=changes)
            await deliver(client, db_session, mirror, old, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (await link_of(db_session, issue)).link_state == "transferred"
        assert len(await comments(db_session, issue)) == 1

    async def test_a_private_target_that_is_not_connected_is_not_named(self, client, db_session, mirror, queued):
        old = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, old, change("opened", 0, issue_id=1, number=1), queued)
        result = await deliver(client, db_session, mirror, old, transferred(private=True), queued)
        issue = await the_issue(db_session, mirror)
        row = await link_of(db_session, issue)
        assert (row.link_state, row.repo_full_name) == ("transferred", REPO)
        assert result is not None
        assert "gadgets" not in " ".join([*await comments(db_session, issue), result.detail])

    @pytest.mark.parametrize("arrived_first", [True, False])
    async def test_a_public_issue_does_not_follow_into_a_private_repository(
        self, client, db_session, mirror, queued, arrived_first
    ):
        mirror.project.is_public = True
        await db_session.commit()
        quiet = block(mirror, notify_user_ids=[])
        old = await connect(client, db_session, mirror, mirror_block=quiet)
        new = await connect(client, db_session, mirror, mirror_block=quiet, repo=NEW_REPO)
        await deliver(client, db_session, mirror, old, change("opened", 0, issue_id=1, number=1), queued)
        events = [(old, transferred(private=True)), (new, arrived(private=True, title="Secret"))]
        for integration, payload in reversed(events) if arrived_first else events:
            await deliver(client, db_session, mirror, integration, payload, queued)
        await support.settle(db_session)
        public, private = await mirrored_issues(db_session, mirror.project)
        assert (public.is_private, public.subject) == (False, FIRST_TITLE)
        assert (await link_of(db_session, public)).link_state == "transferred"
        assert "gadgets" not in " ".join(await comments(db_session, public))
        assert private.is_private and private.subject == "Secret"
        assert (await link_of(db_session, private)).link_state == "linked"


class TestRename:
    async def test_a_rename_is_followed_and_never_undone(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        opened = change("opened", 0, repo_updated_at="2026-12-20T10:00:00Z")
        await deliver(client, db_session, mirror, integration, opened, queued)
        renamed = change("edited", 1, repo="acme/widgets-two", repo_updated_at="2026-12-20T11:00:00Z")
        result = await deliver(client, db_session, mirror, integration, renamed, queued)
        assert result is not None and "renamed from example-org/widgets to acme/widgets-two" in result.detail
        # A delivery from before the rename arrives late.
        late = change("closed", 2, state="closed", repo_updated_at="2026-12-20T10:30:00Z")
        await deliver(client, db_session, mirror, integration, late, queued)
        await db_session.refresh(integration)
        assert (integration.repo_full_name, integration.repo_url) == (
            "acme/widgets-two",
            "https://forge.example.com/acme/widgets-two",
        )
        issue = await the_issue(db_session, mirror)
        row = await link_of(db_session, issue)
        assert (row.repo_full_name, row.external_state) == ("acme/widgets-two", "closed")
        assert row.external_url == "https://forge.example.com/acme/widgets-two/issues/8"
        assert await refs(db_session, issue) == [("acme/widgets-two#8", True), (f"{REPO}#8", False)]

    async def test_a_link_created_during_the_rename_gets_the_new_name(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        # As if a worker that read the old name committed the link after the rename.
        integration.repo_full_name = NEW_REPO
        integration.repo_url = f"https://forge.example.com/{NEW_REPO}"
        await db_session.commit()
        await deliver(client, db_session, mirror, integration, change("closed", 1, repo=NEW_REPO), queued)
        row = await link_of(db_session, issue)
        assert (row.repo_full_name, row.external_url) == (
            NEW_REPO,
            f"https://forge.example.com/{NEW_REPO}/issues/8",
        )
        assert (await refs(db_session, issue))[0] == (f"{NEW_REPO}#8", True)

    async def test_the_new_name_of_a_private_repository_stays_off_public_issues(
        self, client, db_session, mirror, queued
    ):
        mirror.project.is_public = True
        await db_session.commit()
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        for minute, action in ((1, "closed"), (2, "reopened")):
            state = "closed" if action == "closed" else "open"
            payload = change(
                action,
                minute,
                state=state,
                repo="acme/codename",
                private=True,
                repo_updated_at="2026-12-20T11:00:00Z",
            )
            await deliver(client, db_session, mirror, integration, payload, queued)
        await db_session.refresh(integration)
        assert integration.repo_full_name == "acme/codename"
        assert (await link_of(db_session, issue)).repo_full_name == REPO
        written = [*await comments(db_session, issue), *(ref for ref, _ in await refs(db_session, issue))]
        assert len(written) == 3 and "codename" not in " ".join(written)

    async def test_a_name_another_connection_has_is_not_taken(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await connect(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        payload = change("edited", 1, title="Newer", repo=NEW_REPO, repo_updated_at="2026-12-20T11:00:00Z")
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        assert result is not None and "another connection of this project already has" in result.detail
        await db_session.refresh(integration)
        assert integration.repo_full_name == REPO
        assert (await the_issue(db_session, mirror)).subject == "Newer"

    @pytest.mark.parametrize("name", ["../evil", "acme/wid gets", "acme/a/b", "acme/<b>"])
    async def test_a_name_that_is_no_repository_name_is_not_taken(self, client, db_session, mirror, queued, name):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        payload = change("edited", 1, repo=name, repo_updated_at="2026-12-20T11:00:00Z")
        await deliver(client, db_session, mirror, integration, payload, queued)
        await db_session.refresh(integration)
        assert integration.repo_full_name == REPO

    async def test_the_old_name_with_another_id_is_another_repository(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        resp = await post_issue(client, mirror, integration, change("edited", 1, repo_id=42, title="Squatter"))
        assert resp.status_code == 200 and resp.json()["status"] == "ignored"
