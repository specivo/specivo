"""Whose word counts for a copied comment: every situation against every event, as a table.

``comments`` states the rules; each row says which events may still change
the issue's comments. Everything else must leave them exactly as they were.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import select, update

from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredComment, MirroredIssue
from specivo.models.journal import Journal
from specivo.models.project import Project
from tests.fixtures.forge_hooks import REPO, comment_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, deliver, post_issue
from tests.integration.test_issue_mirror_moves import NEW_REPO, NEW_REPO_ID, REPO_ID, transferred
from tests.integration.test_issue_mirror_updates import at, change, connect_early

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

ALL = frozenset({"created", "edited", "deleted"})
NONE: frozenset[str] = frozenset()
DELETION = frozenset({"deleted"})
#: The repositories as the forge names them, and a claim to be the other one.
OLD = {"repo": REPO, "repo_id": REPO_ID}
NEW = {"repo": NEW_REPO, "repo_id": NEW_REPO_ID}


@dataclass(frozen=True)
class Row:
    """*setup* steps, then an event through *sender* with *says* in its payload."""

    name: str
    allowed: frozenset[str]
    setup: tuple[str, ...] = ()
    sender: str = "first"
    says: dict[str, Any] = field(default_factory=lambda: dict(OLD))


ROWS = [
    Row("its own repository", ALL),
    Row("its own repository, without an id", ALL, says={"repo": REPO, "repo_id": None}),
    # Another repository of the project knows both ids and claims what it likes.
    Row("another repository", NONE, sender="second", says=NEW),
    Row("another repository, without an id", NONE, sender="second", says={"repo": NEW_REPO, "repo_id": None}),
    Row("another repository naming this id", NONE, sender="second", says={"repo": NEW_REPO, "repo_id": REPO_ID}),
    Row("another repository, no ids known", NONE, ("forget ids",), "second", {"repo": NEW_REPO, "repo_id": None}),
    Row("another repository, link let go", NONE, ("disconnect first",), "second", NEW),
    # A transfer hands the comments over with the issue.
    # Its own copies, from before: a deletion can be processed after the transfer.
    Row("the old repository after a transfer", DELETION, ("transfer",)),
    Row("the old repository naming the new issue", NONE, ("transfer",), says={**OLD, "issue_id": 501}),
    Row("the new repository after a transfer", ALL, ("transfer",), "second", {**NEW, "issue_id": 501}),
    Row("the new repository naming the old issue", NONE, ("transfer",), "second", NEW),
    # The comment is known, but under another issue than the event names.
    Row("another issue of the repository", NONE, says={**OLD, "issue_id": 2, "number": 2}),
    # What happened to the issue here and there.
    Row("moved to another project", NONE, ("move",)),
    Row("deleted in Specivo", NONE, ("delete issue",)),
    Row("deleted on the forge", DELETION, ("deleted there",)),
    Row("private repository, open issue", DELETION, ("open to everybody",), says={**OLD, "private": True}),
    Row(
        "private repository, private issue", ALL, ("open to everybody", "private issue"), says={**OLD, "private": True}
    ),
    # The switches.
    Row("comments off", frozenset({"edited", "deleted"}), ("comments off",)),
    Row("mirroring off", NONE, ("mirroring off",)),
]


async def _prepare(step: str, client, db, mirror, queued, first) -> None:
    issue = await db.scalar(select(Issue).where(Issue.project_id == mirror.project.id).order_by(Issue.id).limit(1))
    if step == "forget ids":
        await db.execute(update(MirroredIssue).values(external_repo_id=None))
        first.external_repo_id = None
    elif step == "disconnect first":
        path = f"{support.repositories_path(mirror.project)}{first.id}/"
        assert (await client.delete(path, headers=mirror.headers)).status_code == 204
        db.expunge(first)
    elif step == "transfer":
        await deliver(client, db, mirror, first, transferred(2), queued)
    elif step == "move":
        issue.project_id = mirror.other.id
        issue.sequence_number = 900
    elif step == "delete issue":
        await db.delete(issue)
    elif step == "deleted there":
        await deliver(client, db, mirror, first, change("deleted", 2, issue_id=1, number=1), queued)
    elif step == "open to everybody":
        await db.execute(update(Project).where(Project.id == mirror.project.id).values(is_public=True))
    elif step == "private issue":
        issue.is_private = True
    else:
        off = {"comments": False} if step == "comments off" else {"enabled": False}
        stored = dict(first.settings)
        first.settings = {**stored, "issue_mirror": {**stored["issue_mirror"], **off}}
    await db.commit()


async def _state(db) -> list[tuple[int, str | None]]:
    rows = await db.execute(
        select(Journal.id, Journal.notes)
        .join(MirroredComment, MirroredComment.journal_id == Journal.id, isouter=True)
        .where(Journal.source == "forge")
        .order_by(Journal.id)
        .execution_options(populate_existing=True)
    )
    return [(row.id, row.notes) for row in rows]


@pytest.mark.parametrize("action", sorted(ALL))
@pytest.mark.parametrize("row", ROWS, ids=lambda row: row.name)
async def test_who_may_change_the_comments(client, db_session, mirror, queued, row, action):
    quiet = block(mirror, notify_user_ids=[])
    first = await connect_early(client, db_session, mirror, mirror_block=quiet)
    second = await connect_early(client, db_session, mirror, mirror_block=quiet, repo=NEW_REPO)
    for number in (1, 2):
        await deliver(client, db_session, mirror, first, change("opened", 0, issue_id=number, number=number), queued)
    known = comment_payload(issue_id=1, number=1, text="First words", created_at=at(0))
    await deliver(client, db_session, mirror, first, known, queued)
    for step in row.setup:
        await _prepare(step, client, db_session, mirror, queued, first)

    before = await _state(db_session)
    says = {"issue_id": 1, "number": 1, "created_at": at(0), **row.says}
    event = {"action": action, "text": "Other words", "written_at": at(1), "changed_at": at(5), **says}
    if action == "created":
        event |= {"comment_id": 12, "written_at": at(5)}
    sender = first if row.sender == "first" else second
    resp = await post_issue(client, mirror, sender, comment_payload(**event), event="issue_comment")
    assert resp.status_code in (200, 202)
    await db_session.commit()
    await support.settle(db_session)

    after = await _state(db_session)
    if row.name == "another issue of the repository":
        # The comment of issue 1 stays; the event only ever speaks about issue 2.
        assert [entry for entry in after if entry in before] == before
        copies = await db_session.execute(
            select(Journal.issue_id).join(MirroredComment, MirroredComment.journal_id == Journal.id)
        )
        assert len(set(copies.scalars())) == len(after)
        return
    if action not in row.allowed:
        assert after == before
    elif action == "created":
        assert len(after) == len(before) + 1
        assert "Other words" in (after[-1][1] or "")
    else:
        assert len(after) == len(before) and after != before
        words = "Other words" if action == "edited" else "This comment was deleted on GitHub."
        assert any(words in (notes or "") for _id, notes in after)
        assert not any("First words" in (notes or "") for _id, notes in after)
