"""Whose word counts for a mirrored issue: one repository's webhook never changes another's, nor another project's."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update

from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.repository import RepositoryDelivery
from tests.fixtures.forge_hooks import REPO
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, connect, deliver, delivery_row, mirrored_issues
from tests.integration.test_issue_mirror_moves import (
    NEW_REPO,
    NEW_REPO_ID,
    REPO_ID,
    arrived,
    link_of,
    refs,
    transferred,
)
from tests.integration.test_issue_mirror_updates import (
    FIRST_BODY,
    FIRST_TITLE,
    change,
    comments,
    connect_early,
    the_issue,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued


async def _two_repositories(client, db, mirror, queued):
    """Two connected repositories; issue 1 of the first one is mirrored."""
    quiet = block(mirror, notify_user_ids=[])
    first = await connect_early(client, db, mirror, mirror_block=quiet)
    second = await connect_early(client, db, mirror, mirror_block=quiet, repo=NEW_REPO)
    await deliver(client, db, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
    return first, second


class TestUnknownRepositoryId:
    @pytest.mark.parametrize("unknown", ["payload", "link", "both"])
    async def test_an_unknown_id_gives_no_access(self, client, db_session, mirror, queued, unknown):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        if unknown != "payload":
            await db_session.execute(update(MirroredIssue).values(external_repo_id=None))
            await db_session.commit()
        for action in ("edited", "closed", "deleted", "transferred"):
            forged = change(action, 50, issue_id=1, number=1, title="Forged", repo=NEW_REPO, repo_id=NEW_REPO_ID)
            if unknown != "link":
                del forged["repository"]["id"]
            result = await deliver(client, db_session, mirror, second, forged, queued)
            assert result is not None and (result.status, result.reason) == ("ignored", "other_repository")
        issue = await the_issue(db_session, mirror)
        row = await link_of(db_session, issue)
        assert (issue.subject, row.link_state, row.integration_id) == (FIRST_TITLE, "linked", first.id)
        assert await comments(db_session, issue) == []

    @pytest.mark.parametrize("reconnected", [True, False])
    async def test_the_own_repository_is_followed_without_an_id(self, client, db_session, mirror, queued, reconnected):
        own = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, own, change("opened", 0, issue_id=1, number=1), queued)
        await db_session.execute(update(MirroredIssue).values(external_repo_id=None))
        await db_session.commit()
        if reconnected:
            path = f"{support.repositories_path(mirror.project)}{own.id}/"
            assert (await client.delete(path, headers=mirror.headers)).status_code == 204
            db_session.expunge(own)
            own = await connect(client, db_session, mirror)
        edited = change("edited", 1, issue_id=1, number=1, title="Second title")
        await deliver(client, db_session, mirror, own, edited, queued)
        issue = await the_issue(db_session, mirror)
        assert issue.subject == "Second title"
        assert (await link_of(db_session, issue)).integration_id == own.id


async def _disconnect(client, db, mirror, integration) -> None:
    path = f"{support.repositories_path(mirror.project)}{integration.id}/"
    assert (await client.delete(path, headers=mirror.headers)).status_code == 204
    db.expunge(integration)


class TestClaimedRepository:
    async def test_naming_the_id_of_another_connected_repository_gives_no_access(
        self, client, db_session, mirror, queued
    ):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        # The second one's own id is not known yet, so it could be told any.
        forged = change("edited", 50, issue_id=1, number=1, title="Forged", repo=NEW_REPO)
        result = await deliver(client, db_session, mirror, second, forged, queued)
        assert result is not None and (result.status, result.reason) == ("ignored", "other_repository")
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, (await link_of(db_session, issue)).integration_id) == (FIRST_TITLE, first.id)

    async def test_a_link_nobody_follows_is_not_free_for_another_repository(self, client, db_session, mirror, queued):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        await db_session.execute(update(MirroredIssue).values(external_repo_id=None))
        await _disconnect(client, db_session, mirror, first)
        forged = change("edited", 50, issue_id=1, number=1, title="Forged", repo=NEW_REPO, repo_id=NEW_REPO_ID)
        result = await deliver(client, db_session, mirror, second, forged, queued)
        assert result is not None and result.reason == "other_repository"
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, (await link_of(db_session, issue)).integration_id) == (FIRST_TITLE, None)

    async def test_a_connection_moved_to_another_repository_lets_its_links_go(self, client, db_session, mirror, queued):
        first = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
        resp = await client.patch(
            f"{support.repositories_path(mirror.project)}{first.id}/",
            json={"repo_full_name": NEW_REPO, "repo_url": f"https://forge.example.com/{NEW_REPO}"},
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text
        await db_session.refresh(first)
        again = await connect(client, db_session, mirror)
        edited = change("edited", 1, issue_id=1, number=1, title="Second title")
        await deliver(client, db_session, mirror, again, edited, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, (await link_of(db_session, issue)).integration_id) == ("Second title", again.id)

    @pytest.mark.parametrize("connected", [True, False])
    async def test_the_old_repository_changes_nothing_after_the_transfer(
        self, client, db_session, mirror, queued, connected
    ):
        quiet = block(mirror, notify_user_ids=[])
        first = await connect_early(client, db_session, mirror, mirror_block=quiet)
        if connected:
            await connect_early(client, db_session, mirror, mirror_block=quiet, repo=NEW_REPO)
        await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
        # An edit that is still on its way is in the transfer's payload too.
        await deliver(client, db_session, mirror, first, transferred(title="Before the transfer"), queued)
        for minute, action in ((1, "edited"), (50, "edited"), (51, "closed"), (52, "deleted")):
            late = change(action, minute, issue_id=1, number=1, title="Late", state="closed")
            result = await deliver(client, db_session, mirror, first, late, queued)
            assert result is not None and result.reason == "unchanged"
        issue = await the_issue(db_session, mirror)
        row = await link_of(db_session, issue)
        assert (issue.subject, row.external_state) == ("Before the transfer", "open")
        assert row.link_state == ("linked" if connected else "transferred")


async def _save(client, db, mirror, integration, repo: str) -> dict:
    """A manager saves the settings form with the repository *repo*."""
    path = f"{support.repositories_path(mirror.project)}{integration.id}/"
    values = {"repo_full_name": repo, "repo_url": f"https://forge.example.com/{repo}", "scope": "project"}
    resp = await client.patch(path, json=values, headers=mirror.headers)
    assert resp.status_code == 200, resp.text
    await db.refresh(integration)
    return resp.json()


class TestConfiguredName:
    """What a manager entered is trusted; an id or a name from a payload never widens it."""

    async def test_a_false_id_does_not_lock_the_real_repository_out(self, client, db_session, mirror, queued):
        quiet = block(mirror, notify_user_ids=[])
        first = await connect_early(client, db_session, mirror, mirror_block=quiet)
        second = await connect_early(client, db_session, mirror, mirror_block=quiet, repo=NEW_REPO)
        # The second one says the first one's id before the first one does.
        await deliver(client, db_session, mirror, second, change("opened", 0, issue_id=9, repo=NEW_REPO), queued)
        await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
        await deliver(client, db_session, mirror, first, change("edited", 1, issue_id=1, title="Second"), queued)
        await db_session.refresh(first)
        await db_session.refresh(second)
        assert first.external_repo_id == second.external_repo_id == str(REPO_ID)
        _theirs, issue = await mirrored_issues(db_session, mirror.project)
        await db_session.refresh(issue)
        assert issue.subject == "Second"

    async def test_an_id_alone_takes_over_nothing(self, client, db_session, mirror, queued):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        await _disconnect(client, db_session, mirror, first)
        forged = change("edited", 50, issue_id=1, number=1, title="Forged", repo=NEW_REPO)
        result = await deliver(client, db_session, mirror, second, forged, queued)
        assert result is not None and result.reason == "other_repository"
        assert (await the_issue(db_session, mirror)).subject == FIRST_TITLE

    async def test_a_name_from_a_rename_takes_over_nothing_until_it_is_saved(self, client, db_session, mirror, queued):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        await db_session.execute(update(MirroredIssue).values(external_repo_id=None))
        await _disconnect(client, db_session, mirror, first)
        named = {"repo": NEW_REPO, "repo_id": NEW_REPO_ID, "repo_updated_at": "2026-12-20T10:00:00Z"}
        await deliver(client, db_session, mirror, second, change("opened", 0, issue_id=501, **named), queued)
        # It says it is called what the disconnected one was.
        named |= {"repo": REPO, "repo_updated_at": "2026-12-20T11:00:00Z"}
        forged = change("edited", 50, issue_id=1, number=1, title="Forged", **named)
        result = await deliver(client, db_session, mirror, second, forged, queued)
        assert result is not None and result.reason == "other_repository"
        # Saving the form as it was confirms nothing.
        shown = await _save(client, db_session, mirror, second, NEW_REPO)
        assert (shown["repo_full_name"], shown["reported_repo_name"]) == (NEW_REPO, REPO)
        assert shown["reported_repo_url"] == f"https://forge.example.com/{REPO}"
        result = await deliver(client, db_session, mirror, second, forged, queued)
        assert result is not None and result.reason == "other_repository"
        issue = (await mirrored_issues(db_session, mirror.project))[0]
        await db_session.refresh(issue)
        assert issue.subject == FIRST_TITLE
        shown = await _save(client, db_session, mirror, second, REPO)
        assert (shown["repo_full_name"], shown["reported_repo_name"]) == (REPO, None)
        await deliver(client, db_session, mirror, second, {**forged}, queued)
        await db_session.refresh(issue)
        assert issue.subject == "Forged"

    async def test_a_transfer_goes_to_the_name_not_to_the_id(self, client, db_session, mirror, queued):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        third = await connect_early(client, db_session, mirror, repo="acme/third")
        claim = change("opened", 0, issue_id=9, repo="acme/third", repo_id=NEW_REPO_ID)
        await deliver(client, db_session, mirror, third, claim, queued)
        issue = (await mirrored_issues(db_session, mirror.project))[0]
        # The name says the second one, whose id is not known yet; the id says the third one.
        result = await deliver(client, db_session, mirror, first, transferred(title="Not taken"), queued)
        assert result is not None and (result.status, result.reason) == ("ignored", "repository_unclear")
        row = await link_of(db_session, issue)
        await db_session.refresh(issue)
        assert (row.external_id, row.integration_id, issue.subject) == ("1", first.id, FIRST_TITLE)
        # Once the second one has sent its id, the same event sent again goes there.
        own = change("opened", 0, issue_id=700, repo=NEW_REPO, repo_id=NEW_REPO_ID)
        await deliver(client, db_session, mirror, second, own, queued)
        await deliver(client, db_session, mirror, first, transferred(), queued)
        row = await link_of(db_session, issue)
        assert (row.external_id, row.integration_id) == ("501", second.id)

    async def test_connecting_the_old_repository_again_brings_its_links_back(self, client, db_session, mirror, queued):
        moved, _second = await _two_repositories(client, db_session, mirror, queued)
        other = "acme/third"
        await _save(client, db_session, mirror, moved, other)
        # The moved connection says it still is the old repository.
        for payload in (
            change("opened", 0, issue_id=9, repo=other),
            change("edited", 50, issue_id=1, number=1, title="Forged", repo=other),
        ):
            result = await deliver(client, db_session, mirror, moved, payload, queued)
        assert result is not None and result.reason == "other_repository"
        again = await connect_early(client, db_session, mirror)
        await deliver(client, db_session, mirror, again, change("edited", 1, issue_id=1, title="Second"), queued)
        issue = (await mirrored_issues(db_session, mirror.project))[0]
        await db_session.refresh(issue)
        assert (issue.subject, (await link_of(db_session, issue)).integration_id) == ("Second", again.id)

    async def test_a_transfer_goes_to_the_repository_that_has_the_name_now(self, client, db_session, mirror, queued):
        first, renamed = await _two_repositories(client, db_session, mirror, queued)
        named = {"repo_id": NEW_REPO_ID, "repo_updated_at": "2026-12-20T10:00:00Z"}
        await deliver(
            client, db_session, mirror, renamed, change("opened", 0, issue_id=9, repo=NEW_REPO, **named), queued
        )
        named["repo_updated_at"] = "2026-12-20T11:00:00Z"
        await deliver(
            client, db_session, mirror, renamed, change("closed", 1, issue_id=9, repo="acme/third", **named), queued
        )
        # Another repository has the old name now.
        await _save(client, db_session, mirror, renamed, "acme/third")
        current = await connect_early(client, db_session, mirror, repo=NEW_REPO)
        payload = transferred()
        payload["changes"]["new_repository"]["id"] = 777
        await deliver(client, db_session, mirror, first, payload, queued)
        issue = (await mirrored_issues(db_session, mirror.project))[0]
        assert (await link_of(db_session, issue)).integration_id == current.id

    async def test_only_the_name_that_was_shown_is_confirmed(self, client, db_session, mirror, queued):
        own = await connect(client, db_session, mirror)
        named = {"issue_id": 1, "number": 1}
        await deliver(client, db_session, mirror, own, change("opened", 0, **named), queued)
        named |= {"repo": NEW_REPO, "repo_updated_at": "2026-12-20T11:00:00Z"}
        await deliver(client, db_session, mirror, own, change("edited", 1, title="Second title", **named), queued)
        path = f"{support.repositories_path(mirror.project)}{own.id}/"

        async def confirm(name: str):
            return await client.patch(path, json={"confirm_reported_name": name}, headers=mirror.headers)

        # Renamed once more while the page was open.
        resp = await confirm("acme/shown-before")
        assert resp.status_code == 409, resp.text
        assert resp.json()["errors"][0]["code"] == "repository_name_changed"
        shown = (await client.get(path, headers=mirror.headers)).json()
        assert (shown["repo_full_name"], shown["reported_repo_name"]) == (REPO, NEW_REPO)

        resp = await confirm(NEW_REPO)
        assert resp.status_code == 200, resp.text
        saved = resp.json()
        assert (saved["repo_full_name"], saved["repo_url"]) == (NEW_REPO, shown["reported_repo_url"])
        assert saved["reported_repo_name"] is None
        assert (await link_of(db_session, await the_issue(db_session, mirror))).integration_id == own.id
        # Confirmed already: there is no reported name left.
        assert (await confirm(NEW_REPO)).status_code == 409

    async def test_a_confirmed_rename_keeps_the_links(self, client, db_session, mirror, queued):
        own = await connect(client, db_session, mirror)
        named = {"issue_id": 1, "number": 1}
        await deliver(client, db_session, mirror, own, change("opened", 0, **named), queued)
        named |= {"repo": NEW_REPO, "repo_updated_at": "2026-12-20T11:00:00Z"}
        await deliver(client, db_session, mirror, own, change("edited", 1, title="Second title", **named), queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, own.repo_full_name) == ("Second title", REPO)
        since, known_id = own.issue_mirror_since, own.external_repo_id
        await _save(client, db_session, mirror, own, NEW_REPO)
        assert (own.repo_full_name, own.reported_repo_name) == (NEW_REPO, None)
        assert (own.issue_mirror_since, own.external_repo_id) == (since, known_id)
        await deliver(client, db_session, mirror, own, change("edited", 2, title="Third title", **named), queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, (await link_of(db_session, issue)).repo_full_name) == ("Third title", NEW_REPO)

    async def test_the_new_name_is_accepted_while_nobody_confirmed_it(self, client, db_session, mirror, queued):
        own = await connect(client, db_session, mirror)
        named = {"issue_id": 1, "number": 1, "repo_updated_at": "2026-12-20T11:00:00Z"}
        await deliver(client, db_session, mirror, own, change("opened", 0, repo_updated_at=None, issue_id=1), queued)
        await deliver(client, db_session, mirror, own, change("edited", 1, repo=NEW_REPO, **named), queued)
        # A rotated secret forgets the repository's id.
        own.external_repo_id = None
        await db_session.commit()
        edited = change("edited", 2, title="Second title", repo=NEW_REPO, **named)
        await deliver(client, db_session, mirror, own, edited, queued)
        assert (await the_issue(db_session, mirror)).subject == "Second title"

    async def test_a_reconnected_repository_confirms_a_transfer(self, client, db_session, mirror, queued):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        await _disconnect(client, db_session, mirror, first)
        again = await connect_early(client, db_session, mirror)
        await deliver(client, db_session, mirror, second, arrived(), queued)
        await deliver(client, db_session, mirror, again, transferred(), queued)
        await support.settle(db_session)
        assert (await link_of(db_session, await the_issue(db_session, mirror))).integration_id == second.id

    async def test_a_transfer_without_a_body_keeps_the_description(self, client, db_session, mirror, queued):
        first, _second = await _two_repositories(client, db_session, mirror, queued)
        await deliver(client, db_session, mirror, first, transferred(title="Second title", body=""), queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, issue.description) == ("Second title", FIRST_BODY)


class TestDeletedIssue:
    @pytest.mark.parametrize("old", ["connected", "disconnected"])
    async def test_a_transfer_does_not_bring_a_deleted_issue_back(self, client, db_session, mirror, queued, old):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        if old == "disconnected":
            await _disconnect(client, db_session, mirror, first)
        await db_session.delete(await the_issue(db_session, mirror))
        await db_session.commit()
        await deliver(client, db_session, mirror, second, arrived(), queued)
        edited = change("edited", 9, issue_id=501, number=1, repo=NEW_REPO, repo_id=NEW_REPO_ID)
        await deliver(client, db_session, mirror, second, edited, queued)
        await support.settle(db_session)
        assert await mirrored_issues(db_session, mirror.project) == []


class TestClaimedTransfer:
    async def test_a_claim_alone_never_moves_the_link(self, client, db_session, mirror, queued):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        result = await deliver(client, db_session, mirror, second, arrived(title="Claimed"), queued)
        assert result is not None and (result.status, result.reason) == ("accepted", "waits_for_transfer")
        claim = queued[-1]
        issue = await the_issue(db_session, mirror)
        assert (await link_of(db_session, issue)).integration_id == first.id
        # The old repository never confirms it: the claim gets an issue of its own.
        await db_session.execute(
            update(RepositoryDelivery)
            .where(RepositoryDelivery.id == claim)
            .values(received_at=RepositoryDelivery.received_at - timedelta(hours=2))
        )
        await db_session.commit()
        await support.settle(db_session)
        assert (await delivery_row(db_session, claim)).reason == "mirrored"
        mine, claimed = await mirrored_issues(db_session, mirror.project)
        assert (mine.id, claimed.subject) == (issue.id, "Claimed")
        row = await link_of(db_session, mine)
        assert (row.external_id, row.repo_full_name, row.integration_id) == ("1", REPO, first.id)
        edited = change("edited", 5, issue_id=1, number=1, title="Still followed")
        await deliver(client, db_session, mirror, first, edited, queued)
        await db_session.refresh(mine)
        assert mine.subject == "Still followed"

    @pytest.mark.parametrize("confirmed_first", [True, False])
    async def test_the_old_repository_confirms_the_move(self, client, db_session, mirror, queued, confirmed_first):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        events = [(first, transferred()), (second, arrived())]
        for integration, payload in events if confirmed_first else reversed(events):
            await deliver(client, db_session, mirror, integration, payload, queued)
        await support.settle(db_session)
        issue = await the_issue(db_session, mirror)
        row = await link_of(db_session, issue)
        assert (row.external_id, row.integration_id, row.link_state) == ("501", second.id, "linked")
        assert len(await comments(db_session, issue)) == 1

    async def test_a_confirmation_of_another_issue_does_not_move_it_to_the_claim(
        self, client, db_session, mirror, queued
    ):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        await deliver(client, db_session, mirror, second, arrived(new=501, title="Claimed"), queued)
        await deliver(client, db_session, mirror, first, transferred(new=502), queued)
        await support.settle(db_session)
        mine, claimed = await mirrored_issues(db_session, mirror.project)
        assert (await link_of(db_session, mine)).external_id == "502"
        assert (claimed.subject, (await link_of(db_session, claimed)).external_id) == ("Claimed", "501")

    async def test_a_disconnected_repository_cannot_confirm(self, client, db_session, mirror, queued):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        path = f"{support.repositories_path(mirror.project)}{first.id}/"
        assert (await client.delete(path, headers=mirror.headers)).status_code == 204
        db_session.expunge(first)
        result = await deliver(client, db_session, mirror, second, arrived(title="Claimed"), queued)
        assert result is not None and result.reason == "mirrored"
        mine, claimed = await mirrored_issues(db_session, mirror.project)
        assert (mine.subject, claimed.subject) == (FIRST_TITLE, "Claimed")
        assert (await link_of(db_session, mine)).external_id == "1"

    async def test_naming_an_issue_of_the_new_repository_gives_no_access_to_it(
        self, client, db_session, mirror, queued
    ):
        first, second = await _two_repositories(client, db_session, mirror, queued)
        theirs = change("opened", 0, issue_id=501, number=1, repo=NEW_REPO, repo_id=NEW_REPO_ID, title="Theirs")
        await deliver(client, db_session, mirror, second, theirs, queued)
        await deliver(client, db_session, mirror, first, transferred(old=2, new=501), queued)
        for action in ("edited", "deleted"):
            forged = change(action, 50, issue_id=2, number=2, title="Forged")
            await deliver(client, db_session, mirror, first, forged, queued)
        _mine, issue = await mirrored_issues(db_session, mirror.project)
        await db_session.refresh(issue)
        assert (issue.subject, (await link_of(db_session, issue)).link_state) == ("Theirs", "linked")

    async def test_a_transfer_of_an_older_issue_lets_the_new_one_in_at_once(self, client, db_session, mirror, queued):
        first = await connect(client, db_session, mirror)  # mirrors since now: the issue is older
        second = await connect(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, second, arrived(), queued)
        await deliver(client, db_session, mirror, first, transferred(), queued)
        await support.settle(db_session)
        assert (await link_of(db_session, await the_issue(db_session, mirror))).integration_id == second.id


class TestIssueInAnotherProject:
    async def test_nothing_is_written_outside_the_project_of_the_integration(self, client, db_session, mirror, queued):
        integration = await connect_early(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
        await deliver(client, db_session, mirror, integration, change("opened", 0, issue_id=1, number=1), queued)
        issue = await the_issue(db_session, mirror)
        resp = await client.post(
            f"/api/v1/issues/{issue.display_key}/move/",
            json={"target_project_key": mirror.other.key},
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text
        # Moving it changed the row behind the session's back.
        db_session.expire_all()
        await support.reload_expired(db_session)
        before = (await comments(db_session, issue), await refs(db_session, issue))
        renamed = {"repo": "acme/renamed", "repo_updated_at": "2026-12-20T11:00:00Z"}
        for minute, action in enumerate(("edited", "closed", "deleted", "transferred"), start=1):
            changes = transferred()["changes"] if action == "transferred" else None
            state = "closed" if action == "closed" else "open"
            payload = change(
                action, minute, issue_id=1, number=1, title="Outsider", state=state, changes=changes, **renamed
            )
            result = await deliver(client, db_session, mirror, integration, payload, queued)
            assert result is not None and result.reason == "issue_moved", action
        issue = await db_session.get(Issue, issue.id, populate_existing=True)
        assert issue is not None and (issue.subject, issue.project_id) == (FIRST_TITLE, mirror.other.id)
        assert (await comments(db_session, issue), await refs(db_session, issue)) == before
        row = await link_of(db_session, issue)
        assert (row.link_state, row.external_id, row.repo_full_name) == ("linked", "1", REPO)
