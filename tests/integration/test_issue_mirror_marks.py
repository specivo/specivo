"""Whose word counts for an issue Specivo does not have: a mark binds the connection that set it, as a table.

``work.mark`` states the rule. Each row is a sequence of events through two
connections of one project; it says which connection has the issue at the end.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from specivo.core.config import get_settings
from specivo.core.redis import get_redis
from specivo.core.utils import utcnow
from specivo.hooks.providers import get_provider
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredComment, MirroredIssue
from specivo.models.journal import Journal
from specivo.models.repository import RepositoryDelivery
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import budget, deletions
from specivo.services.issue_mirror import comments as comments_service
from specivo.services.issue_mirror.settings import restart
from specivo.services.issue_mirror.work import MirrorWork, busy, find_mark
from specivo.services.repository_hooks import process_delivery
from tests.fixtures.forge_hooks import REPO, comment_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, deliver, delivery_row, mirrored_issues, post_issue
from tests.integration.test_issue_mirror_moves import NEW_REPO, NEW_REPO_ID, REPO_ID, arrived, link_of, transferred
from tests.integration.test_issue_mirror_updates import at, change, comments, connect_early, the_issue
from tests.sql_plans import plan_of, recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

A, B = "first", "second"
NAMES = {A: {"repo": REPO, "repo_id": REPO_ID}, B: {"repo": NEW_REPO, "repo_id": NEW_REPO_ID}}


def says(action: str, minute: int, sender: str, **values):
    """An event about issue 501, which is issue 1 of the second repository."""
    return change(action, minute, issue_id=501, number=1, **NAMES[sender], **values)


@dataclass(frozen=True)
class Row:
    name: str
    events: tuple[tuple[str, str], ...]
    #: Whose issue it is at the end; None: there is none.
    follower: str | None


ROWS = [
    Row("its own deletion, then opened", ((B, "deleted"), (B, "opened")), None),
    Row("a stranger's deletion, then opened", ((A, "deleted"), (B, "opened")), B),
    Row("a stranger's deletion, then edited", ((A, "deleted"), (B, "edited")), B),
    Row("opened, then a stranger's deletion", ((B, "opened"), (A, "deleted")), B),
    Row("a stranger's deletion, then both deletions", ((A, "deleted"), (B, "deleted"), (B, "opened")), None),
    Row("its own deletion, then a stranger's", ((B, "deleted"), (A, "deleted"), (B, "opened")), None),
    Row("deleted by both, the stranger opens", ((B, "deleted"), (A, "deleted"), (A, "opened")), None),
    Row(
        "taken over, then everything the stranger can say",
        (
            (A, "deleted"),
            (B, "opened"),
            (A, "edited"),
            (A, "closed"),
            (A, "transferred"),
            (A, "deleted"),
            (A, "opened"),
        ),
        B,
    ),
]


async def _two(client, db, mirror):
    quiet = block(mirror, notify_user_ids=[])
    return {
        A: await connect_early(client, db, mirror, mirror_block=quiet),
        B: await connect_early(client, db, mirror, mirror_block=quiet, repo=NEW_REPO),
    }


@pytest.fixture(params=["free", "spent", "given up"])
def marks(request, monkeypatch) -> str:
    """What becomes of a deletion that has to leave a mark: done, waiting, or failed for good.

    The outcome of every test that uses it is the same for all three.
    """
    spend = budget.spend

    async def _spend(what, integration_id):
        if what in (budget.ISSUE_MARKS, budget.COMMENT_MARKS):
            if request.param == "spent":
                raise retry.DeliveryDeferred(utcnow() + timedelta(hours=1), "The hourly limit is reached.")
            if request.param == "given up":
                raise ValueError("broken")
        return await spend(what, integration_id)

    monkeypatch.setattr(budget, "spend", _spend)
    return request.param


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row.name)
@pytest.mark.usefixtures("marks")
async def test_whose_mark_counts(client, db_session, mirror, queued, row):
    connections = await _two(client, db_session, mirror)
    for minute, (sender, action) in enumerate(row.events):
        title = {"title": "Forged"} if sender == A else {}
        await deliver(client, db_session, mirror, connections[sender], says(action, minute, sender, **title), queued)
    await support.settle(db_session)
    if row.follower is None:
        assert await mirrored_issues(db_session, mirror.project) == []
        return
    issue = await the_issue(db_session, mirror)
    link = await link_of(db_session, issue)
    assert (link.integration_id, link.link_state) == (connections[row.follower].id, "linked")
    assert "Forged" not in issue.subject
    assert await comments(db_session, issue) == []


@pytest.mark.usefixtures("marks")
async def test_a_mark_does_not_bring_back_an_issue_deleted_in_specivo(client, db_session, mirror, queued):
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[B], says("opened", 0, B), queued)
    await db_session.delete(await the_issue(db_session, mirror))
    await db_session.commit()
    for sender, action in ((A, "deleted"), (B, "deleted"), (A, "opened"), (B, "opened")):
        await deliver(client, db_session, mirror, connections[sender], says(action, 3, sender), queued)
    assert await mirrored_issues(db_session, mirror.project) == []
    state = await db_session.scalar(select(MirroredIssue.link_state).execution_options(populate_existing=True))
    assert state == "issue_deleted"


@pytest.mark.usefixtures("marks")
@pytest.mark.parametrize("confirmed_first", [True, False])
async def test_a_mark_does_not_stop_a_transfer(client, db_session, mirror, queued, confirmed_first):
    """The old repository marks the new id first: the link still moves there, once."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    await deliver(client, db_session, mirror, connections[A], says("deleted", 1, A), queued)
    events = [(A, transferred()), (B, arrived())]
    for sender, payload in events if confirmed_first else reversed(events):
        await deliver(client, db_session, mirror, connections[sender], payload, queued)
    await support.settle(db_session)
    link = await link_of(db_session, await the_issue(db_session, mirror))
    assert (link.integration_id, link.external_id, link.link_state) == (connections[B].id, "501", "linked")


async def test_marks_go_when_the_connection_gets_another_address(client, db_session, mirror, queued):
    first = (await _two(client, db_session, mirror))[A]
    await deliver(client, db_session, mirror, first, change("deleted", 0, issue_id=7, number=7), queued)
    third = "example-org/thirds"
    resp = await client.patch(
        f"{support.repositories_path(mirror.project)}{first.id}/",
        json={"repo_full_name": third, "repo_url": f"https://forge.example.com/{third}"},
        headers=mirror.headers,
    )
    assert resp.status_code == 200, resp.text
    await db_session.refresh(first)
    opened = change("opened", 0, issue_id=7, number=7, repo=third, repo_id=900)
    await deliver(client, db_session, mirror, first, opened, queued)
    assert (await link_of(db_session, await the_issue(db_session, mirror))).integration_id == first.id


async def _limit(monkeypatch, setting: str, integration) -> None:
    monkeypatch.setattr(get_settings(), setting, 2)
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    redis = await get_redis()
    for one in (budget.ISSUES, budget.ISSUE_MARKS, budget.COMMENTS, budget.COMMENT_MARKS):
        await redis.delete(f"rl:{one.prefix}:{integration.id}")


async def test_made_up_deletions_spend_an_hourly_budget(client, db_session, mirror, queued, monkeypatch):
    first = (await _two(client, db_session, mirror))[A]
    await _limit(monkeypatch, "issue_mirror_issues_per_hour", first)
    for number in (11, 12, 13):
        await deliver(client, db_session, mirror, first, change("deleted", 0, issue_id=number, number=number), queued)
    assert await db_session.scalar(select(func.count()).select_from(MirroredIssue)) == 2
    row = await delivery_row(db_session, queued[-1])
    assert (row.status, row.reason) == ("accepted", "hourly_limit")
    # A repeated one costs nothing, and new issues have a budget of their own.
    again = await deliver(client, db_session, mirror, first, change("deleted", 1, issue_id=11, number=11), queued)
    assert again.status == "processed"
    await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=14, number=14), queued)
    await the_issue(db_session, mirror)


@pytest.mark.usefixtures("marks")
@pytest.mark.parametrize("before", ["deleted", "created"])
async def test_the_old_repository_cannot_occupy_a_comment_id(client, db_session, mirror, queued, before):
    """What it said about an id before the transfer does not stop, or change with, a comment written after it."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    early = comment_payload(
        action=before, comment_id=77, issue_id=1, number=1, text="Occupied", created_at=at(0), written_at=at(1)
    )
    await deliver(client, db_session, mirror, connections[A], early, queued)
    await deliver(client, db_session, mirror, connections[A], transferred(2), queued)
    for action, words in (("created", "Real words"), ("edited", "Better words"), ("deleted", "")):
        real = comment_payload(
            action=action,
            comment_id=77,
            issue_id=501,
            number=1,
            text=words,
            created_at=at(0),
            written_at=at(5),
            changed_at=at(6 if action == "edited" else 5),
            **NAMES[B],
        )
        await deliver(client, db_session, mirror, connections[B], real, queued)
        texts = await comments(db_session, await the_issue(db_session, mirror))
        assert (words or "This comment was deleted on GitHub.") in texts[-1]
        assert sum("Occupied" in text for text in texts) == (before == "created")


async def test_made_up_comment_deletions_spend_an_hourly_budget(client, db_session, mirror, queued, monkeypatch):
    first = (await _two(client, db_session, mirror))[A]
    await _limit(monkeypatch, "issue_mirror_comments_per_hour", first)
    await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
    for number in (21, 22, 23):
        payload = comment_payload(action="deleted", comment_id=number, issue_id=1, number=1, created_at=at(0))
        await deliver(client, db_session, mirror, first, payload, queued)
    assert await db_session.scalar(select(func.count()).select_from(MirroredComment)) == 2
    assert (await delivery_row(db_session, queued[-1])).reason == "hourly_limit"


async def _spend_marks(client, db, mirror, queued, monkeypatch, integration) -> None:
    """The integration has no mark left this hour, neither for issues nor for comments."""
    for setting in ("issue_mirror_issues_per_hour", "issue_mirror_comments_per_hour"):
        await _limit(monkeypatch, setting, integration)
    for number in (91, 92):
        await deliver(client, db, mirror, integration, change("deleted", 0, issue_id=number, number=number), queued)
        gone = comment_payload(action="deleted", comment_id=number, issue_id=1, number=1, created_at=at(0))
        await deliver(client, db, mirror, integration, gone, queued)


def _said(kind: str, action: str, comment_action: str):
    """An event about issue 40, or about comment 40 on the mirrored issue 1."""
    if kind == "issue":
        return change(action, 1, issue_id=40, number=40, title="Secret words", body="Secret words")
    return comment_payload(
        action=comment_action, comment_id=40, issue_id=1, number=1, text="Secret words", created_at=at(0)
    )


async def _stored_text(db) -> list[str]:
    """Where the deleted text still is: the deliveries, the issues, their histories."""
    found = []
    for column in (RepositoryDelivery.payload, Issue.subject, Issue.description, Journal.notes):
        found += [str(value) for value in await db.scalars(select(column)) if "Secret words" in str(value)]
    return found


@pytest.mark.parametrize("kind", ["issue", "comment"])
@pytest.mark.parametrize("ending", ["waits", "backlog_full", "attempts_exhausted", "permanent_error"])
@pytest.mark.parametrize("opened", ["waiting", "later"])
async def test_a_deletion_that_cannot_be_done_yet_takes_the_text_all_the_same(
    client, db_session, mirror, queued, monkeypatch, kind, ending, opened
):
    connections = await _two(client, db_session, mirror)
    first = connections[A]
    await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
    await _spend_marks(client, db_session, mirror, queued, monkeypatch, first)
    new, gone = _said(kind, "opened", "created"), _said(kind, "deleted", "deleted")
    event = "issues" if kind == "issue" else "issue_comment"
    if opened == "waiting":
        # Of another repository, naming the same ids: not touched.
        for integration in (first, connections[B]):
            payload = (
                new if integration is first else {**new, "repository": {**new["repository"], "full_name": NEW_REPO}}
            )
            assert (await post_issue(client, mirror, integration, payload, event=event)).status_code == 202
        await db_session.commit()
    waiting = queued[-2:] if opened == "waiting" else []

    if ending == "backlog_full":
        monkeypatch.setattr(budget, "ISSUE_MIRROR_BACKLOG_MAX", 0)
    elif ending == "attempts_exhausted":
        monkeypatch.setattr(retry, "REPOSITORY_RETRY_MAX_ATTEMPTS", 1)
    if ending in ("attempts_exhausted", "permanent_error"):
        error = busy("busy") if ending == "attempts_exhausted" else ValueError("broken")
        with monkeypatch.context() as patched:
            patched.setattr(budget, "spend", AsyncMock(side_effect=error))
            await deliver(client, db_session, mirror, first, gone, queued)
    else:
        await deliver(client, db_session, mirror, first, gone, queued)
    deletion = queued[-1]
    row = await delivery_row(db_session, deletion)
    assert (row.status, row.reason) == {
        "waits": ("accepted", "hourly_limit"),
        "backlog_full": ("ignored", "backlog_full"),
        "attempts_exhausted": ("failed", "attempts_exhausted"),
        "permanent_error": ("failed", "permanent_error"),
    }[ending]
    if ending != "waits":
        ids = {"action": "deleted", "issue": {"id": 40 if kind == "issue" else 1}}
        assert row.payload == (ids if kind == "issue" else {**ids, "comment": {"id": 40}})
    if waiting:
        mine, other = [await delivery_row(db_session, row_id) for row_id in waiting]
        assert (mine.status, mine.reason, mine.payload) == ("ignored", "deleted_first", None)
        assert (other.status, "Secret words" in str(other.payload)) == ("accepted", True)
        await db_session.delete(other)
        await db_session.commit()

    result = await deliver(client, db_session, mirror, first, new, queued)
    assert result.status == "processed" and "deleted" in result.detail
    assert await _stored_text(db_session) == []
    assert len(await mirrored_issues(db_session, mirror.project)) == 1


async def test_another_repositorys_waiting_deletion_stops_nothing(client, db_session, mirror, queued, monkeypatch):
    connections = await _two(client, db_session, mirror)
    await _limit(monkeypatch, "issue_mirror_issues_per_hour", connections[A])
    await _limit(monkeypatch, "issue_mirror_issues_per_hour", connections[B])
    for number in (91, 92, 501):
        forged = change("deleted", 0, issue_id=number, number=number)
        await deliver(client, db_session, mirror, connections[A], forged, queued)
    assert (await delivery_row(db_session, queued[-1])).status == "accepted"
    await deliver(client, db_session, mirror, connections[B], says("opened", 0, B), queued)
    link = await link_of(db_session, await the_issue(db_session, mirror))
    assert link.integration_id == connections[B].id


async def test_a_transfer_dated_early_does_not_lose_the_copies(client, db_session, mirror, queued):
    """The old repository's date of the transfer is a claim: the comment is the same one all the same."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    written = {"comment_id": 77, "created_at": at(0), "written_at": at(1)}
    early = comment_payload(issue_id=1, number=1, text="Copied words", **written)
    await deliver(client, db_session, mirror, connections[A], early, queued)
    moved = transferred(2, updated_at="1990-01-01T00:00:00Z")
    await deliver(client, db_session, mirror, connections[A], moved, queued)
    gone = comment_payload(action="deleted", issue_id=501, number=1, changed_at=at(5), **written, **NAMES[B])
    await deliver(client, db_session, mirror, connections[B], gone, queued)
    texts = await comments(db_session, await the_issue(db_session, mirror))
    assert not any("Copied words" in text for text in texts)


@pytest.mark.usefixtures("marks")
@pytest.mark.parametrize("known", [True, False])
async def test_a_deletion_leaves_a_waiting_transfer_its_ids(client, db_session, mirror, queued, known):
    """The link still moves; the text in the waiting delivery goes."""
    connections = await _two(client, db_session, mirror)
    if known:
        await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    moving = transferred(2, title="Secret words", body="Secret words")
    moving["changes"]["new_issue"] |= {"title": "Secret words", "body": "Secret words"}
    assert (await post_issue(client, mirror, connections[A], moving)).status_code == 202
    await db_session.commit()
    waiting = queued[-1]
    await deliver(client, db_session, mirror, connections[A], change("deleted", 3, issue_id=1, number=1), queued)
    row = await delivery_row(db_session, waiting)
    assert row.status == "accepted" and "Secret words" not in str(row.payload)
    await deliver(client, db_session, mirror, connections[B], arrived(), queued)
    await support.settle(db_session)
    issue = await the_issue(db_session, mirror)
    link = await link_of(db_session, issue)
    assert (link.integration_id, link.external_id, link.link_state) == (connections[B].id, "501", "linked")
    assert issue.subject and await _stored_text(db_session) == []


async def _comment_77(
    client, db, mirror, queued, integration, action, *, issue_id=1, written, changed=6, text="", names=None
):
    payload = comment_payload(
        action=action, comment_id=77, issue_id=issue_id, number=1, text=text, created_at=at(0),
        written_at=at(written), changed_at=at(changed), **(names or {}),
    )  # fmt: skip
    return await deliver(client, db, mirror, integration, payload, queued)


@pytest.mark.parametrize("before", ["done", "given up"])
async def test_a_comment_after_the_transfer_waits_whatever_was_deleted_before_it(
    client, db_session, mirror, queued, monkeypatch, before
):
    """The old repository deleted "its" comment 77; the new one's own comment 77 meets the hourly limit."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    with monkeypatch.context() as patched:
        if before == "given up":
            patched.setattr(budget, "spend", AsyncMock(side_effect=ValueError("broken")))
        await _comment_77(client, db_session, mirror, queued, connections[A], "deleted", written=1)
    await deliver(client, db_session, mirror, connections[A], transferred(2), queued)

    wait = retry.DeliveryDeferred(utcnow(), "The hourly limit is reached.")
    said = {"issue_id": 501, "written": 5, "text": "Real words", "names": NAMES[B]}
    with monkeypatch.context() as patched:
        patched.setattr(budget, "spend", AsyncMock(side_effect=wait))
        await _comment_77(client, db_session, mirror, queued, connections[B], "created", **said)
    row = await delivery_row(db_session, queued[-1])
    assert (row.status, row.reason) == ("accepted", "hourly_limit")
    await support.settle(db_session)
    assert any("Real words" in text for text in await comments(db_session, await the_issue(db_session, mirror)))


@pytest.mark.usefixtures("marks")
@pytest.mark.parametrize("sender", [A, B])
@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("action", ["created", "edited"])
async def test_a_comment_deleted_before_the_transfer_stays_gone(
    client, db_session, mirror, queued, sender, known, action
):
    """Its late events name either repository; it was written before the transfer all the same."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    if known:
        await _comment_77(client, db_session, mirror, queued, connections[A], "created", written=1, text="Secret words")
    await _comment_77(client, db_session, mirror, queued, connections[A], "deleted", written=1)
    await deliver(client, db_session, mirror, connections[A], transferred(2), queued)
    said = {"issue_id": 1 if sender == A else 501, "written": 1, "text": "Secret words", "names": NAMES[sender]}
    await _comment_77(client, db_session, mirror, queued, connections[sender], action, **said)
    await support.settle(db_session)
    assert await _stored_text(db_session) == []


async def test_a_late_edit_does_not_write_into_a_copy_whose_deletion_was_given_up(
    client, db_session, mirror, queued, monkeypatch
):
    first = (await _two(client, db_session, mirror))[A]
    await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=1, number=1), queued)
    said = {"comment_id": 40, "issue_id": 1, "number": 1, "created_at": at(0), "written_at": at(1)}
    await deliver(client, db_session, mirror, first, comment_payload(text="First words", **said), queued)
    with monkeypatch.context() as patched:
        patched.setattr(comments_service, "_delete", AsyncMock(side_effect=ValueError("broken")))
        gone = comment_payload(action="deleted", changed_at=at(3), **said)
        await deliver(client, db_session, mirror, first, gone, queued)
    edited = comment_payload(action="edited", text="Secret words", changed_at=at(2), **said)
    result = await deliver(client, db_session, mirror, first, edited, queued)
    assert "was deleted before" in result.detail
    assert await _stored_text(db_session) == []


async def test_a_given_up_deletion_does_not_outlive_the_address(client, db_session, mirror, queued, monkeypatch):
    first = (await _two(client, db_session, mirror))[A]
    with monkeypatch.context() as patched:
        patched.setattr(budget, "spend", AsyncMock(side_effect=ValueError("broken")))
        await deliver(client, db_session, mirror, first, change("deleted", 0, issue_id=7, number=7), queued)
    assert (await delivery_row(db_session, queued[-1])).payload is not None
    resp = await client.patch(
        f"{support.repositories_path(mirror.project)}{first.id}/",
        json={"repo_url": f"https://other.example.com/{REPO}"},
        headers=mirror.headers,
    )
    assert resp.status_code == 200, resp.text
    assert (await delivery_row(db_session, queued[-1])).payload is None


async def test_the_search_for_a_deletion_reads_its_index(client, db_session, mirror, queued):
    first = (await _two(client, db_session, mirror))[A]
    for comment_id in (None, "40"):
        with recorded(db_session, "'deleted'") as statements:
            await db_session.scalar(select(deletions.is_told(first.id, "40", comment_id)))
        ((statement, parameters),) = statements
        nodes = await plan_of(db_session, statement, parameters, seqscan_off=True)
        (scan,) = [node for node in nodes if node.get("Index Name") == "ix_repository_deliveries_deletions"]
        assert "'id'" in scan["Index Cond"]


async def test_taking_back_marks_uses_the_index_of_rows_without_an_issue(client, db_session, mirror):
    first = (await _two(client, db_session, mirror))[A]
    with recorded(db_session, "UPDATE mirrored_issues SET applied") as statements:
        await restart(db_session, first)
    ((statement, parameters),) = statements
    nodes = await plan_of(db_session, statement, parameters, seqscan_off=True)
    assert "ix_mirrored_issues_without_issue" in [node.get("Index Name") for node in nodes]


async def test_deletions_have_a_rate_limit_of_their_own():
    from specivo.hooks.development import KIND_ISSUE
    from specivo.services.issue_mirror import intake

    buckets = {
        action: intake.mirror_budget(KIND_ISSUE, {"action": action}) for action in ("opened", "edited", "deleted")
    }
    assert len(set(buckets.values())) == 3


@pytest.mark.usefixtures("marks")
async def test_an_issue_deleted_in_its_new_repository_is_not_created_by_the_old_ones_event(
    client, db_session, mirror, queued
):
    """Neither was mirrored: the new repository's deletion counts for the transfer that arrives after it."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[B], says("deleted", 4, B), queued)
    late = transferred(2, title="Secret words", body="Secret words")
    await deliver(client, db_session, mirror, connections[A], late, queued)
    await deliver(client, db_session, mirror, connections[B], arrived(title="Secret words"), queued)
    await support.settle(db_session)
    assert await mirrored_issues(db_session, mirror.project) == []


@pytest.mark.usefixtures("marks")
async def test_the_old_repository_takes_back_only_what_it_supplied(client, db_session, mirror, queued):
    """Not a copy the new repository changed since, nor one it made itself."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    await _comment_77(client, db_session, mirror, queued, connections[A], "created", written=1, text="First words")
    await deliver(client, db_session, mirror, connections[A], transferred(2), queued)
    said = {"issue_id": 501, "written": 1, "changed": 7, "text": "Newer words", "names": NAMES[B]}
    await _comment_77(client, db_session, mirror, queued, connections[B], "edited", **said)
    await _comment_77(client, db_session, mirror, queued, connections[A], "deleted", written=1)
    texts = await comments(db_session, await the_issue(db_session, mirror))
    assert any("Newer words" in text for text in texts)


async def test_a_deleted_issue_stays_gone_for_a_transfer_also_while_its_deletion_waits(
    client, db_session, mirror, queued, marks
):
    """Deleted in Specivo, moved on within the forge, deleted there: nothing brings it back."""
    connections = await _two(client, db_session, mirror)
    await deliver(client, db_session, mirror, connections[A], change("opened", 0, issue_id=1, number=1), queued)
    await db_session.delete(await the_issue(db_session, mirror))
    await db_session.commit()
    await deliver(client, db_session, mirror, connections[B], arrived(), queued)
    await deliver(client, db_session, mirror, connections[B], says("deleted", 4, B), queued)
    await deliver(client, db_session, mirror, connections[B], arrived(), queued)
    await support.settle(db_session)
    assert await mirrored_issues(db_session, mirror.project) == []


async def test_the_reason_of_a_mark_counts_more_than_a_waiting_deletion(client, db_session, mirror, queued):
    first = (await _two(client, db_session, mirror))[A]
    db_session.add(
        MirroredIssue(
            project_id=mirror.project.id, provider="github", host="forge.example.com", external_id="40",
            external_number=40, repo_full_name=REPO, link_state="issue_deleted",
            applied={"marks": {str(first.id): "issue_deleted"}},
        )
    )  # fmt: skip
    await db_session.commit()
    assert (await post_issue(client, mirror, first, _said("issue", "deleted", ""))).status_code == 202
    await db_session.commit()
    event = get_provider("github").parse_issue(change("opened", 0, issue_id=40, number=40))
    assert event is not None
    work = MirrorWork(db_session, first, event, "forge.example.com", utcnow())
    assert await find_mark(work, first, "40") == "issue_deleted"


@pytest.mark.parametrize("told", ["waits", "given up"])
async def test_text_that_arrives_after_a_deletion_does_not_wait(client, db_session, mirror, queued, monkeypatch, told):
    """A comment and an arriving issue that would wait for something else end at once."""
    connections = await _two(client, db_session, mirror)
    assert (
        await post_issue(client, mirror, connections[A], change("opened", 0, issue_id=1, number=1))
    ).status_code == 202
    await db_session.commit()
    wait = retry.DeliveryDeferred(utcnow() + timedelta(hours=1), "The hourly limit is reached.")
    if told == "given up":
        monkeypatch.setattr(budget, "ISSUE_MIRROR_BACKLOG_MAX", 0)
    await _comment_77(client, db_session, mirror, queued, connections[A], "deleted", written=1)
    with monkeypatch.context() as patched:
        patched.setattr(budget, "spend", AsyncMock(side_effect=wait))
        await deliver(client, db_session, mirror, connections[B], says("deleted", 4, B), queued)
    monkeypatch.setattr(budget, "ISSUE_MIRROR_BACKLOG_MAX", 100)
    await _comment_77(client, db_session, mirror, queued, connections[A], "created", written=1, text="Secret words")
    late = await delivery_row(db_session, queued[-1])
    await deliver(client, db_session, mirror, connections[B], arrived(title="Secret words"), queued)
    arriving = await delivery_row(db_session, queued[-1])
    for row in (late, arriving):
        assert (row.status, row.reason, row.payload) == ("ignored", "deleted_first", None)


@pytest.mark.parametrize("opened", ["waiting", "later"])
async def test_a_deletion_counts_while_the_connection_is_disabled(client, db_session, mirror, queued, opened):
    first = (await _two(client, db_session, mirror))[A]
    new, gone = _said("issue", "opened", ""), _said("issue", "deleted", "")
    for payload in (new, gone) if opened == "waiting" else (gone,):
        assert (await post_issue(client, mirror, first, payload)).status_code == 202
    first.is_active = False
    await db_session.commit()
    await process_delivery(db_session, queued[-1])
    first.is_active = True
    await db_session.commit()
    if opened == "waiting":
        await support.settle(db_session)
    else:
        await deliver(client, db_session, mirror, first, new, queued)
    assert await mirrored_issues(db_session, mirror.project) == []
    assert await _stored_text(db_session) == []


async def test_a_new_url_on_the_same_host_keeps_what_was_deleted(client, db_session, mirror, queued):
    first = (await _two(client, db_session, mirror))[A]
    assert (await post_issue(client, mirror, first, _said("issue", "deleted", ""))).status_code == 202
    await db_session.commit()
    resp = await client.patch(
        f"{support.repositories_path(mirror.project)}{first.id}/",
        json={"repo_url": f"http://forge.example.com/{REPO}"},
        headers=mirror.headers,
    )
    assert resp.status_code == 200, resp.text
    row = await delivery_row(db_session, queued[-1])
    assert (row.status, row.reason) == ("accepted", None)
    await db_session.refresh(first)
    await deliver(client, db_session, mirror, first, _said("issue", "opened", ""), queued)
    assert await mirrored_issues(db_session, mirror.project) == []
