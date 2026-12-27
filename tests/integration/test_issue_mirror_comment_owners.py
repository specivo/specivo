"""Who may do what to a copied comment once its issue went through three repositories.

Every repository names every issue id and every comment: the one the issue is
in now may do everything, an earlier one may delete the copies it supplied.
Anything else leaves the comments and their rows exactly as they were.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from specivo.models.issue_mirror import MirroredComment
from specivo.models.journal import Journal
from tests.fixtures.forge_hooks import REPO, comment_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, deliver
from tests.integration.test_issue_mirror_moves import NEW_REPO, NEW_REPO_ID, REPO_ID
from tests.integration.test_issue_mirror_updates import at, change, connect_early

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

A, B, C = "first", "second", "third"
SENDERS = (A, B, C)
NAMES: dict[str, dict[str, Any]] = {
    A: {"repo": REPO, "repo_id": REPO_ID},
    B: {"repo": NEW_REPO, "repo_id": NEW_REPO_ID},
    C: {"repo": "acme/third", "repo_id": 7003},
}
#: The id of the one issue in each repository, and of the comment written there, with its minute.
ISSUE = {A: 1, B: 501, C: 901}
COMMENT = {A: (71, 1), B: (72, 5), C: (73, 9)}
DELETED = "This comment was deleted on GitHub."


class World:
    def __init__(self, client, db, mirror, queued) -> None:
        self.client, self.db, self.mirror, self.queued = client, db, mirror, queued
        self.connections: dict[str, Any] = {}

    async def connect(self, name: str) -> None:
        quiet = block(self.mirror, notify_user_ids=[])
        self.connections[name] = await connect_early(
            self.client, self.db, self.mirror, mirror_block=quiet, repo=NAMES[name]["repo"]
        )

    async def reconnect(self, name: str) -> None:
        old = self.connections[name]
        path = f"{support.repositories_path(self.mirror.project)}{old.id}/"
        assert (await self.client.delete(path, headers=self.mirror.headers)).status_code == 204
        self.db.expunge(old)
        await self.connect(name)
        assert self.connections[name].id != old.id

    async def send(self, name: str, payload: dict[str, Any]):
        return await deliver(self.client, self.db, self.mirror, self.connections[name], payload, self.queued)

    async def transfer(self, old: str, new: str, minute: int) -> None:
        changes = {
            "new_issue": {"id": ISSUE[new], "number": 1},
            "new_repository": {"id": NAMES[new]["repo_id"], "full_name": NAMES[new]["repo"], "private": False},
        }
        moved = change("transferred", minute, issue_id=ISSUE[old], number=1, changes=changes, **NAMES[old])
        await self.send(old, moved)

    async def comment(self, name: str, action: str, number: int, written: int, *, issue: str = "", **values: Any):
        said = {"changed_at": at(written), **values}
        payload = comment_payload(
            action=action, comment_id=number, issue_id=ISSUE[issue or name], number=1, created_at=at(0),
            written_at=at(written), **said, **NAMES[name],
        )  # fmt: skip
        return await self.send(name, payload)

    async def state(self) -> dict[int, str]:
        """The text of every comment there is, by its Specivo id."""
        rows = await self.db.execute(
            select(Journal.id, Journal.notes)
            .where(Journal.source == "forge", Journal.notes.like("%comment%"))
            .execution_options(populate_existing=True)
        )
        return {row.id: row.notes for row in rows}

    async def rows(self) -> int:
        return len((await self.db.scalars(select(MirroredComment.id))).all())


@pytest.fixture
async def world(client, db_session, mirror, queued) -> World:
    made = World(client, db_session, mirror, queued)
    for name in SENDERS:
        await made.connect(name)
    await made.send(A, change("opened", 0, issue_id=1, number=1))
    return made


async def _through_all(world: World) -> dict[str, int]:
    """Move the issue from A to B to C with a comment written in each; the Specivo ids of the copies."""
    copies: dict[str, int] = {}
    for name, before, minute in ((A, None, 0), (B, A, 3), (C, B, 7)):
        if before is not None:
            await world.transfer(before, name, minute)
        number, written = COMMENT[name]
        known = set(await world.state())
        await world.comment(name, "created", number, written, text=f"Words of {name}")
        (copies[name],) = [key for key, text in (await world.state()).items() if key not in known and "Words" in text]
    return copies


def _allowed(sender: str, issue: str, owner: str, action: str) -> bool:
    if issue != sender or action == "created":
        return False
    return sender == C or (action == "deleted" and owner == sender)


@pytest.mark.parametrize("again", [False, True], ids=["connected", "connected again"])
@pytest.mark.parametrize("issue", SENDERS)
@pytest.mark.parametrize("sender", SENDERS)
async def test_after_two_transfers(world, sender, issue, again):
    copies = await _through_all(world)
    if again:
        await world.reconnect(sender)
    changed_at = 10
    for owner in SENDERS:
        number, written = COMMENT[owner]
        for action in ("created", "edited", "deleted"):
            changed_at += 1
            before, rows = await world.state(), await world.rows()
            await world.comment(
                sender, action, number, written, issue=issue, text="Other words", changed_at=at(changed_at)
            )
            after = await world.state()
            if _allowed(sender, issue, owner, action):
                expected = "Other words" if action == "edited" else DELETED
                assert expected in after.pop(copies[owner])
                before.pop(copies[owner])
            assert after == before, (owner, action)
            assert await world.rows() == rows, (owner, action)


async def test_a_deletion_processed_after_the_next_transfer_reaches_its_own_copy(world):
    """Also with a false date: the row is found by its ids alone, and no other row is made or let go."""
    copies = await _through_all(world)
    for name in (A, B):
        await world.comment(name, "deleted", COMMENT[name][0], 30)
        assert DELETED in (await world.state())[copies[name]]
    assert await world.rows() == 3


async def test_the_deletion_of_the_present_repository_is_not_blocked_by_an_earlier_one(world):
    await world.comment(A, "created", 71, 1, text="Secret words")
    await world.transfer(A, B, 3)
    # Not its copy: nothing is remembered for the new repository.
    await world.comment(A, "deleted", 79, 30)
    await world.comment(B, "deleted", 71, 1, changed_at=at(6))
    assert not any("Secret words" in text for text in (await world.state()).values())


@pytest.mark.parametrize("deleted", ["before", "after", "never"])
async def test_an_earlier_repository_occupies_no_id(world, deleted):
    """It copied, and maybe deleted, a comment under an id that a comment of the new repository gets."""
    await world.comment(A, "created", 77, 1, text="Occupied")
    if deleted == "before":
        await world.comment(A, "deleted", 77, 1)
    await world.transfer(A, B, 3)
    if deleted == "after":
        await world.comment(A, "deleted", 77, 1)
    for action, words, changed_at in (("created", "Real words", 5), ("edited", "Better words", 6)):
        await world.comment(B, action, 77, 5, text=words, changed_at=at(changed_at))
        assert any(words in text for text in (await world.state()).values())


async def test_a_copy_dated_ahead_does_not_stand_for_a_later_comment_of_its_author(world):
    await world.comment(A, "created", 77, 5, text="Dated ahead")
    await world.transfer(A, B, 3)
    await world.comment(B, "created", 78, 5, text="Real words")
    texts = list((await world.state()).values())
    assert any("Real words" in text for text in texts) and any("Dated ahead" in text for text in texts)


@pytest.mark.parametrize("new_id", [None, REPO_ID], ids=["no id", "its own id"])
async def test_a_repository_that_gave_the_issue_away_does_not_follow_it(client, db_session, mirror, queued, new_id):
    """The new one is not connected yet, and the old one is vague about it."""
    world = World(client, db_session, mirror, queued)
    await world.connect(A)
    await world.send(A, change("opened", 0, issue_id=1, number=1))
    changes = {
        "new_issue": {"id": 501, "number": 1},
        "new_repository": {"id": new_id, "full_name": NEW_REPO, "private": False},
    }
    await world.send(A, change("transferred", 3, issue_id=1, number=1, changes=changes))
    await world.comment(A, "created", 71, 4, issue=B, text="Not its issue")
    assert not any("Not its issue" in text for text in (await world.state()).values())
    await world.connect(B)
    await world.comment(B, "created", 72, 5, text="Real words")
    # A false id leaves the issue to nobody: it names a repository that B is not.
    assert any("Real words" in text for text in (await world.state()).values()) is (new_id is None)


async def test_a_new_url_on_the_same_host_does_not_lose_a_waiting_deletion(client, db_session, mirror, queued):
    world = World(client, db_session, mirror, queued)
    await world.connect(A)
    await world.send(A, change("opened", 0, issue_id=1, number=1))
    await world.comment(A, "created", 71, 1, text="Secret words")
    gone = comment_payload(action="deleted", comment_id=71, issue_id=1, number=1, created_at=at(0), written_at=at(1))
    resp = await support.post_issue(client, mirror, world.connections[A], gone, event="issue_comment")
    assert resp.status_code == 202
    await db_session.commit()
    path = f"{support.repositories_path(mirror.project)}{world.connections[A].id}/"
    resp = await client.patch(path, json={"repo_url": f"http://forge.example.com/{REPO}"}, headers=mirror.headers)
    assert resp.status_code == 200, resp.text
    await support.settle(db_session)
    assert not any("Secret words" in text for text in (await world.state()).values())
