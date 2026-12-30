"""Later changes of a mirrored GitHub issue: edits, closing, reopening, deletion, in every order."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update

from specivo.core.exceptions import ValidationError
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.journal import Journal
from specivo.models.lookups import IssueStatus
from specivo.models.reaction import Mention
from specivo.models.repository import RepositoryDelivery, RepositoryIntegration
from specivo.schemas.issue import IssueUpdate
from specivo.services.issue_mirror.links import mirror_link_for_issue
from specivo.services.issue_service import IssueService
from specivo.services.repository_hooks import process_delivery
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.lookups import StatusFactory
from tests.fixtures.forge_hooks import comment_payload, issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import (
    block,
    connect,
    deliver,
    delivery_row,
    git_user,
    mirrored_issues,
    post_issue,
    repositories_path,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

FIRST_TITLE = "Login form loses the password field on resize"
FIRST_BODY = "When the window is narrower than 600px the password field disappears."


def at(minute: int, second: int = 0) -> str:
    return f"2026-12-20T10:{minute:02d}:{second:02d}Z"


def change(action: str, minute: int, **changes: Any) -> dict[str, Any]:
    """An ``issues`` payload whose issue was last updated at *minute*."""
    return issues_payload(action=action, **{"created_at": at(0), "updated_at": at(minute), **changes})


async def connect_early(client, db, mirror, **options: Any) -> RepositoryIntegration:
    """A connected repository that mirrors issues since before the test's issues were opened."""
    integration = await connect(client, db, mirror, **options)
    integration.issue_mirror_since = datetime(2026, 12, 1, tzinfo=UTC)
    await db.commit()
    return integration


async def the_issue(db, mirror) -> Issue:
    issues = await mirrored_issues(db, mirror.project)
    assert len(issues) == 1
    await db.refresh(issues[0])
    return issues[0]


async def the_link(db) -> MirroredIssue:
    link = (await db.execute(select(MirroredIssue).execution_options(populate_existing=True))).scalar_one()
    return link


async def comments(db, issue: Issue) -> list[str]:
    rows = await db.execute(
        select(Journal.notes).where(Journal.issue_id == issue.id, Journal.notes.is_not(None)).order_by(Journal.id)
    )
    return [note for note in rows.scalars() if note]


async def edit(db, mirror, issue: Issue, **values: Any) -> None:
    """Someone of the team edits the issue."""
    await db.refresh(issue)
    await IssueService().update_with_journal(
        db, issue, IssueUpdate(lock_version=issue.lock_version, **values), mirror.manager
    )
    await db.commit()


class TestEdits:
    async def test_an_edit_replaces_the_title_and_body(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        payload = change("edited", 1, title="A better title", body="A better body")
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        assert result is not None and (result.status, result.reason) == ("processed", "updated")
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, issue.description) == ("A better title", "A better body")
        assert (await delivery_row(db_session, queued[-1])).payload is None
        last = (
            await db_session.execute(
                select(Journal).where(Journal.issue_id == issue.id).order_by(Journal.id.desc()).limit(1)
            )
        ).scalar_one()
        assert last.user_id == (await git_user(db_session)).id

    async def test_an_emptied_body_empties_the_description(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        await deliver(client, db_session, mirror, integration, change("edited", 1, body=None), queued)
        assert not (await the_issue(db_session, mirror)).description

    @pytest.mark.parametrize(("field", "mine"), [("subject", "Our title"), ("description", "Our body")])
    async def test_a_field_changed_in_specivo_is_kept(self, client, db_session, mirror, queued, field, mine):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        await edit(db_session, mirror, issue, **{field: mine})
        for minute in (1, 2):
            payload = change("edited", minute, title=f"Theirs {minute}", body=f"Their body {minute}")
            await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        theirs = {"subject": "Theirs 2", "description": "Their body 2"}
        assert {"subject": issue.subject, "description": issue.description} == {**theirs, field: mine}
        link = await mirror_link_for_issue(db_session, issue)
        assert link is not None and link.differs == (field,)

        # Once the team takes the forge's text over, it follows again.
        await edit(db_session, mirror, issue, **{field: theirs[field]})
        link = await mirror_link_for_issue(db_session, issue)
        assert link is not None and link.differs == ()
        payload = change("edited", 3, title="Theirs 3", body="Their body 3")
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, issue.description) == ("Theirs 3", "Their body 3")

    async def test_the_status_never_changes(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        status: IssueStatus = StatusFactory.build(name="Ghm Working")
        db_session.add(status)
        await db_session.flush()
        await edit(db_session, mirror, issue, status_id=status.id)
        closed = change("closed", 1, state="closed", state_reason="completed")
        await deliver(client, db_session, mirror, integration, closed, queued)
        assert (await the_issue(db_session, mirror)).status_id == status.id
        await deliver(client, db_session, mirror, integration, change("reopened", 2), queued)
        issue = await the_issue(db_session, mirror)
        assert issue.status_id == status.id
        url = "https://forge.example.com/example-org/widgets/issues/8"
        assert await comments(db_session, issue) == [
            f"[example-org/widgets#8]({url}) was closed as completed on GitHub.",
            f"[example-org/widgets#8]({url}) was reopened on GitHub.",
        ]

    async def test_a_read_only_field_is_kept_and_the_other_followed(
        self, client, db_session, mirror, queued, monkeypatch
    ):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        real = IssueService._check_update_allowed

        async def _read_only_description(self, session, issue, data, user):
            if data.description is not None:
                raise ValidationError("This field is read-only.", field="description")
            await real(self, session, issue, data, user)

        monkeypatch.setattr(IssueService, "_check_update_allowed", _read_only_description)
        payload = change("closed", 1, title="Their title", body="Their body", state="closed")
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, issue.description) == ("Their title", FIRST_BODY)
        link = await mirror_link_for_issue(db_session, issue)
        assert link is not None and link.differs == ("description",)
        assert len(await comments(db_session, issue)) == 1

    async def test_an_edit_gets_the_treatment_of_new_text(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        before = await db_session.scalar(select(func.count()).select_from(Mention))
        payload = change("edited", 1, title="@ghm_bob \x00look", body="Hi @ghm_bob\x00 and @here")
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert "@ghm_bob" not in issue.subject and "\x00" not in issue.subject
        assert "@ghm_bob" not in issue.description and "@here" not in issue.description
        assert await db_session.scalar(select(func.count()).select_from(Mention)) == before

        await deliver(client, db_session, mirror, integration, change("edited", 2, title="\u200b\u2800"), queued)
        assert (await the_issue(db_session, mirror)).subject == "GitHub issue #8"
        await deliver(client, db_session, mirror, integration, change("edited", 3, title="x" * 400), queued)
        assert len((await the_issue(db_session, mirror)).subject) == 256

    async def test_an_issue_mirrored_before_fingerprints_follows_unless_edited(
        self, client, db_session, mirror, queued
    ):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        await edit(db_session, mirror, issue, subject="Our title")
        await db_session.execute(update(MirroredIssue).values(applied={}))
        await db_session.commit()
        payload = change("edited", 1, title="Their title", body="Their body")
        await deliver(client, db_session, mirror, integration, payload, queued)
        issue = await the_issue(db_session, mirror)
        assert (issue.subject, issue.description) == ("Our title", "Their body")

    async def test_text_from_a_private_repository_stays_out_of_a_public_issue(self, client, db_session, mirror, queued):
        mirror.project.is_public = True
        await db_session.commit()
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        payload = change("edited", 1, title="Secret plan", body="Secret body", private=True)
        result = await deliver(client, db_session, mirror, integration, payload, queued)
        assert result is not None and result.reason == "changed_in_specivo"
        issue = await the_issue(db_session, mirror)
        assert (issue.is_private, issue.subject, issue.description) == (False, FIRST_TITLE, FIRST_BODY)

        await db_session.execute(update(Issue).where(Issue.id == issue.id).values(is_private=True))
        await db_session.commit()
        payload = change("edited", 2, title="Secret plan", body="Secret body", private=True)
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await the_issue(db_session, mirror)).subject == "Secret plan"


class TestOrder:
    async def test_every_order_ends_in_the_same_state_up_to_the_deletion(self, client, db_session, mirror, queued):
        integration = await connect_early(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
        events = [
            ("opened", 0, {}),
            ("edited", 1, {"title": "Second title"}),
            ("closed", 2, {"title": "Second title", "state": "closed"}),
            ("deleted", 3, {"title": "Second title", "state": "closed"}),
        ]
        expected = {}
        for n, order in enumerate(itertools.permutations(events), start=1):
            seen = {action for action, _minute, _values in itertools.takewhile(lambda e: e[0] != "deleted", order)}
            if seen:
                # Nothing that arrives after the deletion changes the issue.
                title = "Second title" if seen & {"edited", "closed"} else FIRST_TITLE
                expected[n] = (title, "closed" if "closed" in seen else "open", "deleted_on_forge")
            for action, minute, values in order:
                payload = change(action, minute, number=n, issue_id=1000 + n, **values)
                await deliver(client, db_session, mirror, integration, payload, queued)
        rows = await db_session.execute(
            select(
                MirroredIssue.external_number, Issue.subject, MirroredIssue.external_state, MirroredIssue.link_state
            ).join(MirroredIssue, MirroredIssue.issue_id == Issue.id)
        )
        # Where the deletion came first, there is no issue.
        assert len(expected) == 18
        assert {number: tuple(rest) for number, *rest in rows} == expected
        same = await db_session.execute(select(Issue.description, Issue.status_id).distinct())
        assert [tuple(row) for row in same] == [(FIRST_BODY, mirror.status.id)]
        assert await db_session.scalar(select(func.count()).select_from(MirroredIssue)) == 24

    async def test_an_edit_of_the_same_second_counts_when_it_starts_from_the_known_text(
        self, client, db_session, mirror, queued
    ):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        payload = change("edited", 0, title="Quick fix", changes={"title": {"from": FIRST_TITLE}})
        await deliver(client, db_session, mirror, integration, payload, queued)
        assert (await the_issue(db_session, mirror)).subject == "Quick fix"
        stale = change("edited", 0, title="Stale", changes={"title": {"from": "Something else"}})
        await deliver(client, db_session, mirror, integration, stale, queued)
        assert (await the_issue(db_session, mirror)).subject == "Quick fix"
        await deliver(client, db_session, mirror, integration, change("closed", 0, state="closed"), queued)
        assert (await the_link(db_session)).external_state == "closed"

    async def test_a_change_waits_for_the_opened_event_of_an_older_issue(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)  # mirrors since now: the issue is older
        for payload in (change("opened", 0), change("closed", 1, title="Newer", state="closed")):
            assert (await post_issue(client, mirror, integration, payload)).status_code == 202
            await db_session.commit()
        await db_session.refresh(integration)
        opened, closed = queued[-2:]
        result = await process_delivery(db_session, closed)
        await db_session.commit()
        assert result is not None and (result.status, result.reason) == ("accepted", "waits_for_opened")
        await support.reload_expired(db_session)
        await process_delivery(db_session, opened)
        await db_session.commit()
        row = await delivery_row(db_session, closed)
        row.next_attempt_at = None
        await db_session.commit()
        await process_delivery(db_session, closed)
        await db_session.commit()
        assert (await the_issue(db_session, mirror)).subject == "Newer"
        assert (await the_link(db_session)).external_state == "closed"

    async def test_an_event_twice_changes_nothing_more(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        for _ in range(2):
            await deliver(client, db_session, mirror, integration, change("closed", 1, state="closed"), queued)
        for _ in range(2):
            await deliver(client, db_session, mirror, integration, change("deleted", 2, state="closed"), queued)
        assert len(await comments(db_session, await the_issue(db_session, mirror))) == 2

    async def test_opened_again_never_changes_the_issue(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        await deliver(client, db_session, mirror, integration, change("opened", 5, title="Replayed"), queued)
        assert (await the_issue(db_session, mirror)).subject == FIRST_TITLE


class TestUnknownIssue:
    @pytest.mark.parametrize("action", ["edited", "closed", "reopened", "transferred"])
    async def test_a_change_creates_only_an_issue_opened_after_turning_on(
        self, client, db_session, mirror, queued, action
    ):
        integration = await connect(client, db_session, mirror)
        assert integration.issue_mirror_since is not None
        result = await deliver(client, db_session, mirror, integration, change(action, 1), queued)
        assert result is not None and (result.status, result.reason) == ("ignored", "not_mirrored")
        assert (await delivery_row(db_session, queued[-1])).payload is None
        assert await mirrored_issues(db_session, mirror.project) == []

        integration.issue_mirror_since = datetime(2026, 12, 20, 10, 0, 0, 500000, tzinfo=UTC)
        await db_session.commit()
        await deliver(client, db_session, mirror, integration, change(action, 1), queued)
        assert (await the_issue(db_session, mirror)).subject == FIRST_TITLE

    @pytest.mark.parametrize("since", [datetime(2026, 12, 1, tzinfo=UTC), None])
    async def test_a_deletion_creates_nothing_and_no_later_event_does(self, client, db_session, mirror, queued, since):
        integration = await connect(client, db_session, mirror)
        integration.issue_mirror_since = since or integration.issue_mirror_since
        await db_session.commit()
        result = await deliver(client, db_session, mirror, integration, change("deleted", 3), queued)
        assert (result.status, result.reason) == ("ignored", "not_mirrored")
        for minute, action in enumerate(("opened", "edited", "closed", "deleted", "transferred", "opened")):
            result = await deliver(client, db_session, mirror, integration, change(action, minute), queued)
            assert result.status == "processed"
        comment = comment_payload(created_at=at(0))
        assert (await deliver(client, db_session, mirror, integration, comment, queued)).status == "processed"
        assert await mirrored_issues(db_session, mirror.project) == []
        link = await the_link(db_session)
        assert (link.link_state, link.issue_id, link.external_url, link.reporter_login) == (
            "deleted_on_forge",
            None,
            None,
            None,
        )
        assert link.applied == {"marks": {str(integration.id): "deleted_on_forge"}}
        payloads = await db_session.scalars(select(RepositoryDelivery.payload))
        assert [payload for payload in payloads if payload is not None] == []

    async def test_a_deletion_ends_the_events_that_wait(self, client, db_session, mirror, queued):
        integration = await connect_early(client, db_session, mirror)
        other = change("opened", 0, issue_id=77, number=77)
        for payload in (change("opened", 0), change("edited", 1), other):
            assert (await post_issue(client, mirror, integration, payload)).status_code == 202
        await db_session.commit()
        waiting = queued[-3:]
        await deliver(client, db_session, mirror, integration, change("deleted", 2), queued)
        rows = [await delivery_row(db_session, row_id) for row_id in waiting]
        assert [(row.status, row.reason, row.payload is None) for row in rows] == [
            ("ignored", "deleted_first", True),
            ("ignored", "deleted_first", True),
            ("accepted", None, False),
        ]
        await process_delivery(db_session, waiting[2])
        await db_session.commit()
        (issue,) = await mirrored_issues(db_session, mirror.project)
        links = await db_session.scalars(select(MirroredIssue).where(MirroredIssue.issue_id == issue.id))
        assert [link.external_number for link in links] == [77]

    async def test_opened_creates_whatever_its_age(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        payload = change("opened", 0, created_at="2020-01-01T00:00:00Z", updated_at="2020-01-01T00:00:00Z")
        await deliver(client, db_session, mirror, integration, payload, queued)
        await the_issue(db_session, mirror)

    async def test_turning_mirroring_off_and_on_moves_the_time(self, client, db_session, mirror):
        integration = await connect(client, db_session, mirror)
        first = integration.issue_mirror_since
        path = f"{repositories_path(mirror.project)}{integration.id}/"

        async def save(**changes: Any):
            body = {"settings": {"issue_mirror": block(mirror, **changes)}}
            resp = await client.patch(path, json=body, headers=mirror.headers)
            assert resp.status_code == 200, resp.text
            await db_session.refresh(integration)
            return integration.issue_mirror_since

        assert await save(notify_user_ids=[]) == first
        assert await save(enabled=False) is None
        assert await save() > first


class TestDeletion:
    async def test_the_issue_stays_when_the_github_issue_is_deleted(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        await deliver(client, db_session, mirror, integration, change("deleted", 1), queued)
        issue = await the_issue(db_session, mirror)
        assert issue.subject == FIRST_TITLE
        assert (await the_link(db_session)).link_state == "deleted_on_forge"
        assert await comments(db_session, issue) == ["example-org/widgets#8 was deleted on GitHub. This issue stays."]

    async def test_a_change_never_brings_a_deleted_specivo_issue_back(self, client, db_session, mirror, queued):
        integration = await connect_early(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        issue = await the_issue(db_session, mirror)
        await db_session.execute(delete(Issue).where(Issue.id == issue.id))
        await db_session.commit()
        assert (await the_link(db_session)).applied == {}
        for action in ("edited", "closed", "reopened", "deleted", "transferred"):
            await deliver(client, db_session, mirror, integration, change(action, 3), queued)
        assert await mirrored_issues(db_session, mirror.project) == []
        assert (await the_link(db_session)).link_state == "issue_deleted"

    async def test_a_reconnected_repository_follows_its_old_links(self, client, db_session, mirror, queued):
        first = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, first, change("opened", 0), queued)
        resp = await client.delete(f"{repositories_path(mirror.project)}{first.id}/", headers=mirror.headers)
        assert resp.status_code == 204, resp.text
        db_session.expunge(first)
        second = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, second, change("edited", 1, title="Newer"), queued)
        assert (await the_issue(db_session, mirror)).subject == "Newer"
        assert (await the_link(db_session)).integration_id == second.id


class TestQueries:
    """Statements of a change without effect, apart from the delivery row's own bookkeeping."""

    # The delivery row: lock, the committed start, the lock again, the result.
    _BOOKKEEPING = 4
    # lock_timeout, the link, the issue (and whether a deletion waits), the link's new time.
    _WITHOUT_EFFECT = 4

    @pytest.mark.usefixtures("pinned_lookup_cache")
    async def test_a_change_without_effect_runs_few_statements(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, change("opened", 0), queued)
        for minute, limit in ((1, self._WITHOUT_EFFECT), (0, 3)):
            resp = await post_issue(client, mirror, integration, change("edited", minute))
            assert resp.status_code == 202
            await db_session.commit()
            db_session.expire_all()
            await db_session.refresh(integration)
            with recorded_statements(db_session) as statements:
                result = await process_delivery(db_session, queued[-1])
            await db_session.commit()
            assert result is not None and result.status == "processed"
            assert len(statements) <= self._BOOKKEEPING + limit, "\n".join(statements)
