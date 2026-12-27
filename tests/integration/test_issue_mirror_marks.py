"""Whose word counts for an issue Specivo does not have: a mark binds the connection that set it, as a table.

``work.mark`` states the rule. Each row is a sequence of events through two
connections of one project; it says which connection has the issue at the end.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from sqlalchemy import func, select

from specivo.core.config import get_settings
from specivo.core.redis import get_redis
from specivo.models.issue_mirror import MirroredComment, MirroredIssue
from specivo.services.issue_mirror import budget
from tests.fixtures.forge_hooks import REPO, comment_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, deliver, delivery_row, mirrored_issues
from tests.integration.test_issue_mirror_moves import NEW_REPO, NEW_REPO_ID, REPO_ID, arrived, link_of, transferred
from tests.integration.test_issue_mirror_updates import at, change, comments, connect_early, the_issue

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


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row.name)
async def test_whose_mark_counts(client, db_session, mirror, queued, row):
    connections = await _two(client, db_session, mirror)
    for minute, (sender, action) in enumerate(row.events):
        title = {"title": "Forged"} if sender == A else {}
        await deliver(client, db_session, mirror, connections[sender], says(action, minute, sender, **title), queued)
    if row.follower is None:
        assert await mirrored_issues(db_session, mirror.project) == []
        return
    issue = await the_issue(db_session, mirror)
    link = await link_of(db_session, issue)
    assert (link.integration_id, link.link_state) == (connections[row.follower].id, "linked")
    assert "Forged" not in issue.subject
    assert await comments(db_session, issue) == []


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
