"""Meeting transcripts on the conversation model: schema ``conv``, partitions, the access mirror and deletes.

What these tests prove, as non-admin readers through REST where a reader is
involved, and by reading the tables where the tables are the point:

- no foreign key joins schema ``conv`` and the core schema, in either
  direction, and none of the old transcript tables exists in ``public``;
- a passage's UUID v7 id names the month partition that holds it, and a
  passage outside the prepared months lands in the kind's default partition
  and is read like any other;
- a restricted meeting's ``conversation_members`` are exactly its user
  participants plus its author after create, roster change, visibility
  change and the author's deletion;
- deleting a meeting, or its project, removes its conversation and every row
  of it in ``conv``, and its passage links;
- a redaction leaves the hidden words only in the two redaction tables: no
  other column of either schema holds them;
- the whole journey runs with every model client failing when called (level 0).
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import month_of
from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.search import EmbeddingModel
from tests.integration.conversation_helpers import SECRET, full_transcript, import_transcript
from tests.integration.meeting_world import World, build_world, call, create_meeting
from tests.integration.project_purge_helpers import request_and_purge

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Every table of ``conv`` that belongs to a conversation, with its key column.
CONV_TABLES = (
    "conversations",
    "conversation_members",
    "speakers",
    "threads",
    "passages",
    "message_keys",
    "passage_attachments",
    "passage_reactions",
    "passage_revisions",
    "passage_redactions",
    "passage_revision_originals",
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "CVC")


@pytest.fixture(autouse=True)
def no_ai(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Level 0: any call into an embedder or a language model fails the test."""
    from specivo.services import embedding_service, llm_client, local_embedder

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a model was called on the no-AI path")

    for cls in (llm_client.OpenAICompatibleClient, local_embedder.LocalEmbedder, embedding_service.EmbeddingService):
        for name in dir(cls):
            if not name.startswith("_") and callable(getattr(cls, name)):
                monkeypatch.setattr(cls, name, refuse)
    yield


async def _meeting(db: AsyncSession, world: World, number: int) -> Meeting:
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    await db.refresh(meeting)
    return meeting


async def _members(db: AsyncSession, conversation_id: int) -> dict[int, str]:
    rows = await db.execute(
        select(ConversationMember.user_id, ConversationMember.role).where(
            ConversationMember.conversation_id == conversation_id
        )
    )
    return dict(rows.all())


async def _rows_of(db: AsyncSession, conversation_id: int) -> dict[str, int]:
    counts = {}
    for table in CONV_TABLES:
        column = "id" if table == "conversations" else "conversation_id"
        counts[table] = int(
            await db.scalar(text(f"SELECT count(*) FROM conv.{table} WHERE {column} = :c"), {"c": conversation_id}) or 0
        )
    return counts


# ---------------------------------------------------------------------------
# The boundary
# ---------------------------------------------------------------------------


async def test_no_foreign_key_joins_conv_and_public(db_session: AsyncSession) -> None:
    rows = (
        await db_session.execute(
            text(
                "SELECT c.conname, src.nspname, dst.nspname FROM pg_constraint c"
                " JOIN pg_class sc ON sc.oid = c.conrelid JOIN pg_namespace src ON src.oid = sc.relnamespace"
                " JOIN pg_class dc ON dc.oid = c.confrelid JOIN pg_namespace dst ON dst.oid = dc.relnamespace"
                " WHERE c.contype = 'f' AND src.nspname <> dst.nspname"
                " AND 'conv' IN (src.nspname, dst.nspname)"
            )
        )
    ).all()
    assert rows == []
    # The check sees conv's own keys, so an empty answer is not a blind one.
    inside = await db_session.scalar(
        text(
            "SELECT count(*) FROM pg_constraint c JOIN pg_class sc ON sc.oid = c.conrelid"
            " JOIN pg_namespace n ON n.oid = sc.relnamespace WHERE c.contype = 'f' AND n.nspname = 'conv'"
        )
    )
    assert int(inside or 0) > 0


async def test_the_old_transcript_tables_do_not_exist_in_public(db_session: AsyncSession) -> None:
    names = ("passages", "meeting_speakers", "passage_revisions", "passage_redactions", "passage_revision_originals")
    found = (
        await db_session.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(:n)"),
            {"n": list(names)},
        )
    ).all()
    assert found == []


# ---------------------------------------------------------------------------
# Partitions
# ---------------------------------------------------------------------------


async def test_a_passage_lives_in_the_partition_of_its_month(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    # Bangkok morning of 3 December 2026: 03:00 UTC, so the December partition (prepared by the migration
    # when it ran in or before that month; else the default one, and the check below says which).
    number = (await create_meeting(client, world))["number"]
    await import_transcript(client, world, number)
    meeting = await _meeting(db_session, world, number)
    rows = (
        await db_session.execute(
            text(
                "SELECT p.id, p.tableoid::regclass::text FROM conv.passages p"
                " WHERE p.kind = 'meeting' AND p.conversation_id = :c ORDER BY p.position"
            ),
            {"c": meeting.conversation_id},
        )
    ).all()
    assert len(rows) == 3
    prepared = set(
        (
            await db_session.execute(
                text(
                    "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
                    " WHERE i.inhparent = 'conv.passages_meeting'::regclass"
                )
            )
        ).scalars()
    )
    for passage_id, partition in rows:
        month = month_of(passage_id)
        expected = f"passages_meeting_{month.year:04d}_{month.month:02d}"
        assert partition == f"conv.{expected if expected in prepared else 'passages_meeting_default'}"


async def test_a_passage_outside_the_prepared_months_lands_in_the_default_partition_and_reads(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = (await create_meeting(client, world, title="Archive call", starts_at="2015-03-02T09:00:00"))["number"]
    await import_transcript(client, world, number)
    meeting = await _meeting(db_session, world, number)
    partitions = (
        (
            await db_session.execute(
                text("SELECT DISTINCT tableoid::regclass::text FROM conv.passages WHERE conversation_id = :c"),
                {"c": meeting.conversation_id},
            )
        )
        .scalars()
        .all()
    )
    assert list(partitions) == ["conv.passages_meeting_default"]
    revisions = (
        (
            await db_session.execute(
                text("SELECT DISTINCT tableoid::regclass::text FROM conv.passage_revisions WHERE conversation_id = :c"),
                {"c": meeting.conversation_id},
            )
        )
        .scalars()
        .all()
    )
    assert list(revisions) == ["conv.passage_revisions_meeting_default"]
    # Read back by a member (a non-admin reader) through the API, in order.
    resp = await call(client, world, "member", "GET", f"{world.base}{number}/passages/")
    assert resp.status_code == 200, resp.text
    assert [p["number"] for p in resp.json()["items"]] == [1, 2, 3]
    assert resp.json()["items"][1]["text"] == "Agreed."
    # One passage by number, the lookup an edit makes.
    lock = resp.json()["items"][1]["lock_version"]
    edit = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/passages/2/",
        json={"text": "Agreed!", "lock_version": lock},
    )
    assert edit.status_code == 200, edit.text


# ---------------------------------------------------------------------------
# The access mirror
# ---------------------------------------------------------------------------


async def test_a_restricted_meetings_members_follow_roster_visibility_and_author(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    author, participant, member = world.user("author"), world.user("participant"), world.user("member")
    created = await create_meeting(
        client, world, title="Board call", visibility="participants", participants=[{"user_id": participant.id}]
    )
    number = created["number"]
    meeting = await _meeting(db_session, world, number)
    conversation = await db_session.get(Conversation, meeting.conversation_id)
    assert conversation is not None and conversation.kind == "meeting" and conversation.number == number
    assert conversation.access == "members"
    assert await _members(db_session, meeting.conversation_id) == {author.id: "owner", participant.id: "member"}

    # Roster change: the member joins, the participant leaves.
    resp = await call(
        client,
        world,
        "author",
        "PUT",
        f"{world.base}{number}/participants/",
        json={"participants": [{"user_id": member.id}]},
    )
    assert resp.status_code == 200, resp.text
    assert await _members(db_session, meeting.conversation_id) == {author.id: "owner", member.id: "member"}

    # Visibility change: open to the project, then restricted again; the members stay the roster.
    meeting = await _meeting(db_session, world, number)
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/",
        json={"visibility": "project", "lock_version": meeting.lock_version},
    )
    assert resp.status_code == 200, resp.text
    await db_session.refresh(conversation)
    assert conversation.access == "project"
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/",
        json={"visibility": "participants", "lock_version": resp.json()["lock_version"]},
    )
    assert resp.status_code == 200, resp.text
    await db_session.refresh(conversation)
    assert conversation.access == "members"
    assert await _members(db_session, meeting.conversation_id) == {author.id: "owner", member.id: "member"}


async def test_a_deleted_author_leaves_no_member_row_and_no_speaker_mapped_to_them(
    db_session: AsyncSession, world: World
) -> None:
    """Users are deactivated, not deleted, by the application; a delete through the ORM still cleans up."""
    from specivo.conversations.models.passage import Speaker
    from specivo.services.meeting_conversation import sync_access
    from tests.factories.meeting import add_meeting
    from tests.factories.user import UserFactory

    gone = UserFactory.build(login="cvc_gone", status="active")
    db_session.add(gone)
    await db_session.flush()
    meeting = await add_meeting(
        db_session, project_id=world.project.id, number=900, author_id=gone.id, visibility="participants"
    )
    from specivo.models.meeting import MeetingParticipant

    db_session.add(MeetingParticipant(meeting_id=meeting.id, user_id=world.user("participant").id))
    speaker = Speaker(
        conversation_id=meeting.conversation_id,
        label="Gone Person",
        label_normalized="gone person",
        user_id=gone.id,
        mapped_by="person",
        mapped_by_id=gone.id,
    )
    db_session.add(speaker)
    await db_session.flush()
    await sync_access(db_session, meeting)
    assert await _members(db_session, meeting.conversation_id) == {
        gone.id: "owner",
        world.user("participant").id: "member",
    }

    await db_session.delete(gone)
    await db_session.flush()
    await db_session.refresh(meeting)
    assert meeting.author_id is None
    assert await _members(db_session, meeting.conversation_id) == {world.user("participant").id: "member"}
    await db_session.refresh(speaker)
    assert (speaker.user_id, speaker.mapped_by_id) == (None, None)


# ---------------------------------------------------------------------------
# Deletes
# ---------------------------------------------------------------------------


async def test_deleting_a_meeting_removes_its_conversation_and_every_row_of_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await full_transcript(client, world, db_session)
    conversation_id = meeting.conversation_id
    before = await _rows_of(db_session, conversation_id)
    assert before["conversations"] == 1 and before["passages"] > 0 and before["passage_revisions"] > 0
    assert before["speakers"] > 0 and before["conversation_members"] > 0
    assert (
        await db_session.scalar(
            select(func.count()).select_from(PassageLink).where(PassageLink.conversation_id == conversation_id)
        )
        == 1
    )
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{meeting.number}/")
    assert resp.status_code == 204, resp.text
    assert all(count == 0 for count in (await _rows_of(db_session, conversation_id)).values())
    links = await db_session.scalar(
        select(func.count()).select_from(PassageLink).where(PassageLink.conversation_id == conversation_id)
    )
    assert links == 0


async def test_deleting_a_project_removes_its_conversations(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    # This fixture also runs on a test stack with the default model seeded.
    await db_session.execute(update(EmbeddingModel).where(EmbeddingModel.is_default).values(is_default=False))
    meeting = await full_transcript(client, world, db_session)
    conversation_id = meeting.conversation_id
    project = world.project
    await request_and_purge(db_session, project, world.user("admin"))
    await db_session.flush()
    assert all(count == 0 for count in (await _rows_of(db_session, conversation_id)).values())
    left = await db_session.scalar(
        select(func.count()).select_from(Conversation).where(Conversation.project_id == project.id)
    )
    assert left == 0
    links = await db_session.scalar(
        select(func.count()).select_from(PassageLink).where(PassageLink.conversation_id == conversation_id)
    )
    assert links == 0


# ---------------------------------------------------------------------------
# Redaction: the hidden words only in the two redaction tables
# ---------------------------------------------------------------------------


async def test_a_redaction_leaves_the_hidden_words_only_in_the_redaction_tables(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.services import acting_principal

    number = (await create_meeting(client, world, title="Vault"))["number"]
    await import_transcript(client, world, number)
    base = f"{world.base}{number}"
    lock = (await call(client, world, "author", "GET", f"{base}/passages/")).json()["items"][2]["lock_version"]
    edit = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{base}/passages/3/",
        json={"text": f"{SECRET} stays here, really.", "lock_version": lock},
    )
    assert edit.status_code == 200, edit.text
    meeting = await _meeting(db_session, world, number)
    from specivo.conversations.api import TranscriptReviewService, get
    from specivo.conversations.schemas.transcript_review import PassageRedactIn

    with acting_principal.signed_in(world.user("author").id):
        await TranscriptReviewService().redact(
            db_session, await get(db_session, meeting.conversation_id), 3, PassageRedactIn(), world.user("author")
        )
    await db_session.flush()
    holders = await _tables_holding(db_session, SECRET)
    assert holders == {"conv.passage_redactions", "conv.passage_revision_originals"}
    # And a reader sees the placeholder, not the words.
    listed = await call(client, world, "member", "GET", f"{base}/passages/")
    assert SECRET not in listed.text and "[redacted]" in listed.text


async def _tables_holding(db: AsyncSession, needle: str) -> set[str]:
    """Every table of ``conv`` and ``public`` with a text, varchar or jsonb column that contains *needle*."""
    columns = (
        await db.execute(
            text(
                "SELECT c.table_schema, c.table_name, c.column_name FROM information_schema.columns c"
                " JOIN pg_class t ON t.relname = c.table_name"
                " JOIN pg_namespace n ON n.oid = t.relnamespace AND n.nspname = c.table_schema"
                " WHERE c.table_schema IN ('conv', 'public') AND NOT t.relispartition AND t.relkind IN ('r', 'p')"
                " AND c.data_type IN ('text', 'character varying', 'jsonb')"
            )
        )
    ).all()
    found = set()
    for schema, table, column in columns:
        hit = await db.scalar(
            text(f'SELECT 1 FROM "{schema}"."{table}" WHERE "{column}"::text LIKE :n LIMIT 1'), {"n": f"%{needle}%"}
        )
        if hit:
            found.add(f"{schema}.{table}")
    return found


async def test_the_rule_run_on_a_deleted_conversation_does_nothing(db_session: AsyncSession) -> None:
    from specivo.services.passage_link_rules import link_conversation

    assert await link_conversation(db_session, 2_000_000_000) is None
