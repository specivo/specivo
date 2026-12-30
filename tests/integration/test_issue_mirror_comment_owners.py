"""Who may do what to a copied comment once its issue went through three repositories.

Every repository names every issue id and every comment: the one the issue is
in now may do everything, an earlier one may delete the copies it supplied.
Anything else leaves the comments and their rows exactly as they were.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select

from specivo.models.issue_mirror import MirroredComment
from specivo.models.journal import Journal
from specivo.models.notification import Notification
from specivo.services.repository_hooks import process_delivery
from tests.fixtures.forge_hooks import REPO, comment_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, deliver
from tests.integration.test_issue_mirror_moves import NEW_REPO, NEW_REPO_ID, REPO_ID
from tests.integration.test_issue_mirror_updates import at, change, connect_early, the_issue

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


async def _accept(world: World, name: str, payload: dict[str, Any], event: str) -> int:
    resp = await support.post_issue(world.client, world.mirror, world.connections[name], payload, event=event)
    assert resp.status_code == 202, resp.text
    await world.db.commit()
    return int(world.queued[-1])


async def _switch(world: World, name: str, how: str) -> None:
    connection = world.connections[name]
    if how == "disabled":
        connection.is_active = False
    else:
        stored = dict(connection.settings)
        connection.settings = {**stored, "issue_mirror": {**stored["issue_mirror"], "enabled": False}}
    await world.db.commit()


@pytest.mark.parametrize("how", ["disabled", "mirroring off"])
@pytest.mark.parametrize("copied", [True, False])
async def test_an_accepted_deletion_only_removes_once_switched_off(world, how, copied):
    if copied:
        await world.comment(A, "created", 71, 1, text="Secret words")
    issue = await the_issue(world.db, world.mirror)
    issue.assigned_to_id = world.mirror.manager.id
    await world.db.commit()
    gone = comment_payload(action="deleted", comment_id=71, issue_id=1, number=1, created_at=at(0), written_at=at(1))
    row_id = await _accept(world, A, gone, "issue_comment")
    await _switch(world, A, how)
    before, rows, told = await world.state(), await world.rows(), await _count(world, Notification)
    entries = await _count(world, Journal)
    await process_delivery(world.db, row_id)
    await world.db.commit()
    after = await world.state()
    assert not any("Secret words" in text for text in after.values())
    assert (after.keys(), await world.rows()) == (before.keys(), rows)
    assert (await _count(world, Notification), await _count(world, Journal)) == (told, entries)
    row = await support.delivery_row(world.db, row_id)
    if copied:
        assert (row.status, row.payload) == ("processed", None)
    else:
        # It is remembered by its ids, as any deletion that was given up.
        assert row.status == "ignored" and row.payload["comment"] == {"id": 71}


@pytest.mark.parametrize("how", ["disabled", "mirroring off"])
async def test_nothing_else_is_done_once_switched_off(world, how):
    await world.comment(A, "created", 71, 1, text="First words")
    before = await world.state()
    accepted = []
    for action, number in (("created", 72), ("edited", 71)):
        payload = comment_payload(
            action=action, comment_id=number, issue_id=1, number=1, created_at=at(0), written_at=at(1), text="More",
            changed_at=at(2),
        )  # fmt: skip
        accepted.append(await _accept(world, A, payload, "issue_comment"))
    accepted.append(await _accept(world, A, change("deleted", 3, issue_id=1, number=1), "issues"))
    await _switch(world, A, how)
    for row_id in accepted:
        await process_delivery(world.db, row_id)
        await world.db.commit()
    assert await world.state() == before
    # Another repository's deletion reaches nothing either.
    foreign = comment_payload(
        action="deleted", comment_id=71, issue_id=1, number=1, created_at=at(0), written_at=at(1), **NAMES[C]
    )
    row_id = await _accept(world, C, foreign, "issue_comment")
    await _switch(world, C, how)
    await process_delivery(world.db, row_id)
    await world.db.commit()
    assert await world.state() == before


@pytest.mark.parametrize("told", ["done", "waits", "given up"])
async def test_nothing_that_arrives_after_the_deletion_of_the_issue_is_written(world, told):
    issue_before = (await the_issue(world.db, world.mirror)).subject
    gone = change("deleted", 3, issue_id=1, number=1)
    if told == "done":
        await world.send(A, gone)
    else:
        row_id = await _accept(world, A, gone, "issues")
        if told == "given up":
            await _switch(world, A, "disabled")
            await process_delivery(world.db, row_id)
            world.connections[A].is_active = True
            await world.db.commit()
    secret = {"title": "Secret words", "body": "Secret words"}
    for action, values in (("edited", {}), ("closed", {"state": "closed"}), ("reopened", {})):
        await world.send(
            A, change(action, 4, issue_id=1, number=1, title="Secret words", body="Secret words", **values)
        )
    await world.comment(A, "created", 71, 5, text="Secret words")
    issue = await the_issue(world.db, world.mirror)
    assert issue.subject == issue_before and "Secret" not in (issue.description or "")
    assert not any("Secret" in text for text in (await world.state()).values())


async def test_a_transfer_after_the_deletion_moves_the_link_without_its_text(world):
    """GitHub may tell of the old issue's deletion before it tells of the transfer."""
    await world.send(A, change("deleted", 2, issue_id=1, number=1))
    changes = {
        "new_issue": {"id": 501, "number": 1},
        "new_repository": {"id": NEW_REPO_ID, "full_name": NEW_REPO, "private": False},
    }
    await world.send(A, change("transferred", 3, issue_id=1, number=1, changes=changes, title="Secret words"))
    assert (await the_issue(world.db, world.mirror)).subject != "Secret words"
    late = change("edited", 4, issue_id=501, number=1, title="From there", **NAMES[B])
    await world.send(B, late)
    assert (await the_issue(world.db, world.mirror)).subject == "From there"


@pytest.mark.parametrize("order", [("deleted", "transferred"), ("transferred", "deleted")])
async def test_a_transfer_out_of_sight_does_not_hide_the_deletion(world, order):
    before = (await the_issue(world.db, world.mirror)).subject
    changes = {
        "new_issue": {"id": 9501, "number": 1},
        "new_repository": {"id": 7999, "full_name": "acme/hidden", "private": True},
    }
    for action in order:
        values = {"changes": changes} if action == "transferred" else {}
        await world.send(A, change(action, 3, issue_id=1, number=1, title=before, **values))
    await world.send(A, change("edited", 4, issue_id=1, number=1, title="Secret words"))
    assert (await the_issue(world.db, world.mirror)).subject == before


async def test_a_copy_removed_once_switched_off_stays_gone_after_an_early_dated_transfer(world):
    await world.comment(A, "created", 71, 1, text="Secret words")
    changes = {
        "new_issue": {"id": 501, "number": 1},
        "new_repository": {"id": NEW_REPO_ID, "full_name": NEW_REPO, "private": False},
    }
    moved = change("transferred", 2, issue_id=1, number=1, changes=changes, updated_at="1990-01-01T00:00:00Z")
    await world.send(A, moved)
    said = {"comment_id": 71, "issue_id": 501, "number": 1, "created_at": at(0), "written_at": at(1), **NAMES[B]}
    row_id = await _accept(world, B, comment_payload(action="deleted", **said), "issue_comment")
    await _switch(world, B, "disabled")
    await process_delivery(world.db, row_id)
    world.connections[B].is_active = True
    await world.db.commit()
    for action in ("edited", "created"):
        await world.send(B, comment_payload(action=action, text="Secret words", changed_at=at(6), **said))
    assert not any("Secret words" in text for text in (await world.state()).values())


async def _count(world: World, model: type) -> int:
    return int(await world.db.scalar(select(func.count()).select_from(model)) or 0)
