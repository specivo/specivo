"""Comments of a mirrored GitHub issue: copied, edited and deleted, in every order, within limits."""

from __future__ import annotations

import itertools
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update

from specivo.core.config import get_settings
from specivo.core.redis import get_redis
from specivo.core.utils import utcnow
from specivo.models.issue_mirror import MirroredComment
from specivo.models.journal import Journal
from specivo.models.notification import Notification
from specivo.models.repository import RepositoryDelivery
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.issue_mirror import budget, quiet
from specivo.services.journal_service import JournalService
from specivo.services.repository_hooks import process_delivery
from tests.fixtures.forge_hooks import REPO, comment_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, deliver, delivery_row, git_user, mirrored_issues, post_issue
from tests.integration.test_issue_mirror_moves import NEW_REPO, NEW_REPO_ID, arrived, transferred
from tests.integration.test_issue_mirror_updates import at, change, connect_early, the_issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

FIRST = "It happens in Firefox as well."


def said(action: str = "created", minute: int = 1, *, second: int = 0, **changes: Any) -> dict[str, Any]:
    """A comment written at minute 1 on issue 1, last changed at *minute*."""
    issue = {"issue_id": 1, "number": 1, "created_at": at(0)}
    return comment_payload(action=action, changed_at=at(minute, second), **{**issue, **changes})


async def copies(db) -> list[Journal]:
    rows = await db.scalars(
        select(Journal)
        .join(MirroredComment, MirroredComment.journal_id == Journal.id)
        .order_by(Journal.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def forge_notes(db) -> list[str]:
    rows = await db.scalars(select(Journal.notes).where(Journal.source == "forge").order_by(Journal.id))
    return [notes or "" for notes in rows]


@pytest.fixture
async def connected(client, db_session, mirror, queued):
    """A repository whose issue 1 is mirrored; Alice watches it."""
    integration = await connect_early(client, db_session, mirror)
    await deliver(client, db_session, mirror, integration, change("opened", 0, issue_id=1, number=1), queued)
    await db_session.execute(delete(Notification))
    await db_session.commit()
    return integration


@pytest.fixture
def send(client, db_session, mirror, queued, connected):
    async def _send(payload: dict[str, Any]):
        return await deliver(client, db_session, mirror, connected, payload, queued)

    return _send


class TestCopying:
    async def test_a_comment_is_written_by_git_with_its_author_and_link(self, db_session, send, queued):
        result = await send(said())
        assert (result.status, result.reason) == ("processed", "comment_copied")
        (copy,) = await copies(db_session)
        url = f"https://forge.example.com/{REPO}/issues/1#issuecomment-11"
        assert copy.notes == f"**robin-example** wrote [on GitHub]({url}):\n\n{FIRST}"
        assert (copy.user_id, copy.source) == ((await git_user(db_session)).id, "forge")
        assert (await delivery_row(db_session, queued[-1])).payload is None

    async def test_every_order_and_repeat_gives_one_comment_with_the_latest_text(self, db_session, send):
        events = [
            ("created", 1, "First"),
            ("edited", 2, "Second"),
            ("edited", 3, "Third"),
        ]
        for n, order in enumerate(itertools.permutations(events), start=1):
            for action, minute, text in (*order, *order):
                await send(said(action, minute, comment_id=100 + n, text=text))
            found = await copies(db_session)
            assert len(found) == n, order
            assert found[-1].notes.endswith("\n\nThird"), order

    async def test_a_deletion_wins_in_every_order(self, db_session, send):
        events = [("created", 1, "First"), ("edited", 2, "Second"), ("deleted", 2, "Second")]
        for n, order in enumerate(itertools.permutations(events), start=1):
            for action, minute, text in (*order, *order):
                await send(said(action, minute, comment_id=200 + n, text=text))
            assert await copies(db_session) == [], order
            notes = await forge_notes(db_session)
            assert not any("First" in text or "Second" in text for text in notes), order

    async def test_edits_within_one_second_follow_the_text_before(self, db_session, send):
        await send(said(text="First"))
        late = said("edited", 1, text="Third", text_before="Second")
        await send(late)
        assert (await copies(db_session))[0].notes.endswith("First")
        await send(said("edited", 1, text="Second", text_before="First"))
        await send(late)
        assert (await copies(db_session))[0].notes.endswith("Third")

    async def test_a_comment_written_before_mirroring_is_not_added_by_an_edit(self, db_session, send):
        old = said("edited", 5, written_at="2026-11-01T10:00:00Z")
        result = await send(old)
        assert (result.status, result.reason) == ("ignored", "not_mirrored")
        assert await copies(db_session) == []

    async def test_a_pull_request_comment_is_ignored(self, client, db_session, mirror, connected):
        payload = said()
        payload["issue"]["pull_request"] = {"url": "https://forge.example.com/pulls/1"}
        resp = await post_issue(client, mirror, connected, payload, event="issue_comment")
        assert resp.json()["status"] == "ignored"
        row = await db_session.scalar(select(RepositoryDelivery).order_by(RepositoryDelivery.id.desc()).limit(1))
        assert (row.reason, row.payload) == ("not_an_issue_comment", None)

    async def test_a_comment_does_not_change_the_issue(self, db_session, mirror, send):
        await send(said(title="Forged title", body="Forged body", state="closed", updated_at=at(9)))
        issue = await the_issue(db_session, mirror)
        assert "Forged" not in f"{issue.subject} {issue.description}"
        assert len(await forge_notes(db_session)) == 1


class TestChangedInSpecivo:
    async def _edit(self, db, mirror, text: str) -> None:
        (copy,) = await copies(db)
        await JournalService().edit_comment(db, copy, mirror.manager, text)
        await db.commit()

    async def test_the_teams_text_stays_until_it_is_the_forges_again(self, db_session, mirror, send):
        await send(said())
        mirrored = (await copies(db_session))[0].notes
        await self._edit(db_session, mirror, "Our summary")
        result = await send(said("edited", 2, text="Theirs"))
        assert result.reason == "changed_in_specivo"
        assert (await copies(db_session))[0].notes == "Our summary"
        await self._edit(db_session, mirror, mirrored.replace(FIRST, "Theirs"))
        await send(said("edited", 3, text="Newest"))
        assert (await copies(db_session))[0].notes.endswith("Newest")

    async def test_a_deletion_removes_the_teams_text_too(self, db_session, mirror, send):
        await send(said())
        await self._edit(db_session, mirror, f"Quoted: {FIRST}")
        await send(said("deleted", 2))
        assert await forge_notes(db_session) == ["*This comment was deleted on GitHub.*"]


class TestBeforeTheIssue:
    async def test_it_waits_for_the_issue(self, client, db_session, mirror, queued):
        integration = await connect_early(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, said(), queued)
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason) == ("accepted", "waits_for_issue")
        await deliver(client, db_session, mirror, integration, said("deleted", 2, comment_id=12), queued)
        assert await mirrored_issues(db_session, mirror.project) == []
        await deliver(client, db_session, mirror, integration, change("opened", 0, issue_id=1, number=1), queued)
        await support.settle(db_session)
        assert len(await copies(db_session)) == 1
        # The deletion that came first keeps its comment out.
        await deliver(client, db_session, mirror, integration, said(comment_id=12), queued)
        assert len(await copies(db_session)) == 1

    async def test_it_gives_up_after_a_while(self, client, db_session, mirror, queued):
        integration = await connect_early(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, said(), queued)
        await db_session.execute(update(RepositoryDelivery).values(received_at=utcnow() - timedelta(minutes=11)))
        await db_session.commit()
        await support.settle(db_session)
        row = await delivery_row(db_session, queued[-1])
        assert (row.status, row.reason, row.payload) == ("ignored", "comment_without_issue", None)

    async def test_a_comment_given_up_is_copied_by_redelivery_once_its_issue_is_there(
        self, client, db_session, mirror, queued
    ):
        integration = await connect_early(client, db_session, mirror)
        old = {"created_at": "2026-11-01T10:00:00Z"}
        await deliver(client, db_session, mirror, integration, said(**old), queued, delivery="ghm-c1")
        opened = change("opened", 0, issue_id=1, number=1, **old)
        await deliver(client, db_session, mirror, integration, opened, queued)
        await deliver(client, db_session, mirror, integration, said(**old), queued, delivery="ghm-c1")
        assert len(await copies(db_session)) == 1

    async def test_past_the_backlog_a_deletion_takes_the_waiting_text_with_it(
        self, client, db_session, mirror, queued, monkeypatch
    ):
        monkeypatch.setattr(budget, "ISSUE_MIRROR_UNKNOWN_ISSUE_MAX", 1)
        integration = await connect_early(client, db_session, mirror)
        for number, action in ((11, "edited"), (12, "edited"), (13, "deleted"), (11, "deleted")):
            await deliver(client, db_session, mirror, integration, said(action, 2, comment_id=number), queued)
        rows = [await delivery_row(db_session, row_id) for row_id in queued[-4:]]
        assert [(row.status, row.reason, row.payload is None) for row in rows] == [
            ("ignored", "deleted_first", True),
            ("ignored", "backlog_full", True),
            ("accepted", "waits_for_issue", False),
            ("ignored", "backlog_full", False),
        ]
        assert "body" not in rows[2].payload["comment"]
        # Only what tells a later delivery that the comment is gone.
        assert rows[3].payload == {"action": "deleted", "issue": {"id": 1}, "comment": {"id": 11}}

    async def test_a_comment_on_an_old_issue_is_ignored_at_once(self, client, db_session, mirror, queued):
        integration = await connect_early(client, db_session, mirror)
        old = said(created_at="2026-11-01T10:00:00Z")
        result = await deliver(client, db_session, mirror, integration, old, queued)
        assert (result.status, result.reason) == ("ignored", "comment_without_issue")
        assert await mirrored_issues(db_session, mirror.project) == []


class TestTransfer:
    async def test_comments_follow_the_issue_and_old_ones_are_not_copied_twice(
        self, client, db_session, mirror, queued, connected
    ):
        new = await connect_early(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, connected, said(), queued)
        await deliver(client, db_session, mirror, connected, transferred(4), queued)
        await deliver(client, db_session, mirror, new, arrived(4), queued)
        there = {"repo": NEW_REPO, "repo_id": NEW_REPO_ID, "issue_id": 501, "number": 1}
        # The forge may give an old comment another id in the new repository: it is still the same one.
        await deliver(client, db_session, mirror, new, said("edited", 6, comment_id=99, text="X", **there), queued)
        await deliver(client, db_session, mirror, new, said("created", 6, comment_id=99, **there), queued)
        (copy,) = await copies(db_session)
        assert copy.notes.endswith("#issuecomment-99):\n\nX")
        # One written at another time is not on the issue here, and is not added either.
        other = said("edited", 6, comment_id=98, written_at=at(2), text="Y", **there)
        assert (await deliver(client, db_session, mirror, new, other, queued)).reason == "not_mirrored"
        assert len(await copies(db_session)) == 1
        fresh = said("created", 6, comment_id=13, written_at=at(6), text="Written there", **there)
        await deliver(client, db_session, mirror, new, fresh, queued)
        await deliver(
            client, db_session, mirror, new, said("edited", 7, comment_id=99, text="Edited there", **there), queued
        )
        first, second = await copies(db_session)
        assert first.notes.endswith("Edited there") and f"/{NEW_REPO}/issues/1#issuecomment-99" in first.notes
        assert second.notes.endswith("Written there")

    async def test_a_deletion_under_a_new_id_removes_the_text_unless_two_share_the_second(
        self, client, db_session, mirror, queued, connected
    ):
        new = await connect_early(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, connected, said(), queued)
        for number, text in ((12, "Twin A"), (13, "Twin B")):
            twin = said("created", 2, comment_id=number, written_at=at(2), text=text)
            await deliver(client, db_session, mirror, connected, twin, queued)
        await deliver(client, db_session, mirror, connected, transferred(4), queued)
        await deliver(client, db_session, mirror, new, arrived(4), queued)
        there = {"repo": NEW_REPO, "repo_id": NEW_REPO_ID, "issue_id": 501, "number": 1}
        await deliver(client, db_session, mirror, new, said("deleted", 6, comment_id=99, **there), queued)
        assert [copy.notes[-6:] for copy in await copies(db_session)] == ["Twin A", "Twin B"]
        twin = said("deleted", 6, comment_id=98, written_at=at(2), **there)
        result = await deliver(client, db_session, mirror, new, twin, queued)
        assert "remove its text by hand" in result.detail
        assert len(await copies(db_session)) == 2

    async def test_an_uncopied_comment_never_takes_the_copy_of_another(
        self, client, db_session, mirror, queued, connected
    ):
        """Written in the second of the copied one, by someone else, or seen after that one got its new id."""
        new = await connect_early(client, db_session, mirror, repo=NEW_REPO)
        await deliver(client, db_session, mirror, connected, said(), queued)
        await deliver(client, db_session, mirror, connected, transferred(4), queued)
        await deliver(client, db_session, mirror, new, arrived(4), queued)
        there = {"repo": NEW_REPO, "repo_id": NEW_REPO_ID, "issue_id": 501, "number": 1}
        for action in ("edited", "deleted"):
            other = said(action, 6, comment_id=12, text="Other", author_id=7, **there)
            await deliver(client, db_session, mirror, new, other, queued)
        (copy,) = await copies(db_session)
        assert copy.notes.endswith(FIRST)
        # The copy is found under its new id; the same author's other comment of that second is not it.
        await deliver(client, db_session, mirror, new, said("edited", 6, comment_id=99, text="X", **there), queued)
        await deliver(client, db_session, mirror, new, said("deleted", 7, comment_id=98, **there), queued)
        (copy,) = await copies(db_session)
        assert copy.notes.endswith("X")

    async def test_a_transfer_dated_in_the_future_keeps_no_comment_out(
        self, client, db_session, mirror, queued, connected
    ):
        new = await connect_early(client, db_session, mirror, repo=NEW_REPO)
        forged = transferred(4)
        forged["issue"]["updated_at"] = "2099-01-01T00:00:00Z"
        await deliver(client, db_session, mirror, connected, forged, queued)
        later = (utcnow() + timedelta(minutes=1)).isoformat()
        there = {"repo": NEW_REPO, "repo_id": NEW_REPO_ID, "issue_id": 501, "number": 1}
        await deliver(client, db_session, mirror, new, said(written_at=later, **there), queued)
        assert len(await copies(db_session)) == 1


class TestSwitch:
    async def test_new_comments_are_not_stored_and_come_back_by_redelivery(
        self, client, db_session, mirror, queued, connected
    ):
        path = f"{support.repositories_path(mirror.project)}{connected.id}/"

        async def _save(**changes: Any) -> None:
            settings = {"settings": {"issue_mirror": block(mirror, **changes)}}
            resp = await client.patch(path, json=settings, headers=mirror.headers)
            assert resp.status_code == 200, resp.text
            assert resp.json()["settings"]["issue_mirror"]["comments"] is changes.get("comments", True)
            await db_session.refresh(connected)

        await _save(comments=False)
        audit = await db_session.scalar(select(SecurityAuditLog).order_by(SecurityAuditLog.id.desc()).limit(1))
        assert audit.details["comments"] is False
        resp = await post_issue(client, mirror, connected, said(), delivery="ghm-c1", event="issue_comment")
        assert resp.json()["status"] == "ignored"
        row = await db_session.scalar(select(RepositoryDelivery).where(RepositoryDelivery.delivery_id == "ghm-c1"))
        assert (row.reason, row.payload) == ("comments_off", None)
        await _save()
        await deliver(client, db_session, mirror, connected, said(), queued, delivery="ghm-c1")
        assert len(await copies(db_session)) == 1

    async def test_a_block_saved_before_the_switch_existed_copies_comments(self, db_session, connected, send):
        stored = dict(connected.settings["issue_mirror"])
        stored.pop("comments", None)
        connected.settings = {**connected.settings, "issue_mirror": stored}
        await db_session.commit()
        await send(said())
        assert len(await copies(db_session)) == 1


class TestHourlyLimit:
    async def test_new_comments_wait_and_deletions_do_not(
        self, client, db_session, mirror, queued, connected, monkeypatch
    ):
        monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
        monkeypatch.setattr(get_settings(), "issue_mirror_comments_per_hour", 1)
        key = f"rl:{budget.COMMENTS.prefix}:{connected.id}"
        redis = await get_redis()
        await redis.delete(key)
        try:
            await deliver(client, db_session, mirror, connected, said(), queued)
            await deliver(client, db_session, mirror, connected, said(), queued)
            assert await redis.zcard(key) == 1
            await deliver(client, db_session, mirror, connected, said(comment_id=12), queued)
            row = await delivery_row(db_session, queued[-1])
            assert (row.status, row.reason) == ("accepted", "hourly_limit")
            assert "1 mirrored comments" in row.detail
            await deliver(client, db_session, mirror, connected, said("deleted", 2), queued)
            await deliver(client, db_session, mirror, connected, said("deleted", 2, comment_id=12), queued)
            assert await copies(db_session) == []
            row.next_attempt_at = utcnow()
            await db_session.commit()
            await redis.delete(key)
            await process_delivery(db_session, row.id)
            assert await copies(db_session) == []
        finally:
            await redis.delete(key)


class TestNotifications:
    async def _rows(self, db) -> list[Notification]:
        return list(await db.scalars(select(Notification).execution_options(populate_existing=True)))

    async def test_the_assignee_and_watchers_are_told_and_a_login_in_the_text_is_not(self, db_session, mirror, send):
        issue = await the_issue(db_session, mirror)
        issue.assigned_to_id = mirror.manager.id
        await db_session.commit()
        await send(said(text="@ghm_bob please look, @ghm_alice too"))
        rows = await self._rows(db_session)
        assert {(row.user_id, row.kind) for row in rows} == {
            (mirror.alice.id, "comment"),
            (mirror.manager.id, "comment"),
        }

    async def test_an_edit_and_a_deletion_tell_nobody(self, db_session, send):
        await send(said())
        await db_session.execute(delete(Notification))
        await db_session.commit()
        await send(said("edited", 2, text="@ghm_bob now"))
        await send(said("deleted", 3))
        assert await self._rows(db_session) == []

    async def test_past_the_hourly_number_everything_is_written_and_nobody_told(
        self, client, db_session, mirror, queued, connected, monkeypatch, send
    ):
        monkeypatch.setattr(quiet, "ISSUE_MIRROR_NOTICES_PER_HOUR", 2)

        async def _told(payload: dict[str, Any]) -> bool:
            await db_session.execute(delete(Notification))
            await db_session.commit()
            await send(payload)
            return bool(await self._rows(db_session))

        def edited(minute: int) -> dict[str, Any]:
            return change("edited", minute, issue_id=1, number=1, title=f"Title {minute}")

        assert await _told(said())
        assert await _told(edited(2))
        # Comments, edits of the issue and closing it count together.
        assert not await _told(said(comment_id=12))
        assert not await _told(edited(3))
        assert not await _told(change("closed", 4, issue_id=1, number=1, title="Title 3", state="closed"))
        assert (await the_issue(db_session, mirror)).subject == "Title 3"
        assert len(await copies(db_session)) == 2
        # A person's comment is told as ever.
        await JournalService().add_comment(db_session, await the_issue(db_session, mirror), mirror.manager, "Hello")
        await db_session.commit()
        assert len(await self._rows(db_session)) == 1
        # An hour later the mirror is heard again.
        await db_session.execute(update(Journal).values(created_at=func.now() - timedelta(hours=2)))
        assert await _told(edited(5))
