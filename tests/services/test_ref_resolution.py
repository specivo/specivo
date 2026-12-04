"""``resolve_refs``: which cited refs a reader may still open, what changed, and what a hidden ref gives away.

The world (``meeting_world``) has project ``RFR`` (issues, wiki, meetings)
and ``RFRB``, readers of every kind and an agent working for a person. The
rule checked throughout: a ref the reader may not open answers exactly like
one that does not exist, and a batch costs the same statements whatever its
size.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import RESOLVE_REFS_MAX
from specivo.core.exceptions import ValidationError
from specivo.models.auth import ApiKey
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.journal import Journal
from specivo.models.meeting import Meeting, MeetingParticipant
from specivo.models.project import EnabledModule
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.meeting_conversation import sync_access
from specivo.services.permission_service import clear_role_cache
from specivo.services.project_service import ProjectService
from specivo.services.ref_resolution import UNSUPPORTED_TYPE, ResolvedRef, resolve_refs
from specivo.services.wiki_service import WikiService
from specivo.testing.factories.meeting import PassageFactory, add_meeting
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.issue import IssueFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory
from tests.integration.meeting_world import World, add_issue, build_world

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.service,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

P = "RFR"


@dataclasses.dataclass
class Cast:
    world: World
    open_issue: Issue
    private_issue: Issue
    other_issue: Issue
    open_meeting: Meeting
    restricted: Meeting


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    world = await build_world(db_session, P)
    open_issue = await add_issue(db_session, world, "open")
    private_issue = await add_issue(db_session, world, "private", private_by="author")
    other_issue = IssueFactory.build(
        project_id=world.other.id,
        project_key=world.other.key,
        sequence_number=1,
        tracker_id=world.tracker_id,
        status_id=world.status_id,
        priority_id=world.priority_id,
        author_id=world.user("manager").id,
        subject="Other project issue",
    )
    db_session.add(other_issue)
    await db_session.flush()
    other_issue.root_id = other_issue.id
    author = world.user("author")
    await WikiService().create_page(db_session, world.project.id, "Release Process", "Body", author)
    await WikiService().create_page(db_session, world.other.id, "Other Home", "Body", author)
    open_meeting = await add_meeting(
        db_session, project_id=world.project.id, number=1, author_id=author.id, visibility="project"
    )
    restricted = await add_meeting(
        db_session, project_id=world.project.id, number=2, author_id=author.id, visibility="participants"
    )
    for meeting in (open_meeting, restricted):
        for number in (1, 2):
            db_session.add(
                PassageFactory.build(
                    conversation_id=meeting.conversation_id, project_id=world.project.id, number=number
                )
            )
    db_session.add_all(
        [
            Journal(issue_id=open_issue.id, project_id=world.project.id, user_id=author.id, notes="Open", sequence=1),
            Journal(
                issue_id=open_issue.id,
                project_id=world.project.id,
                user_id=author.id,
                notes="Private",
                sequence=2,
                is_private=True,
            ),
        ]
    )
    await db_session.commit()
    clear_role_cache(db_session)
    return Cast(world, open_issue, private_issue, other_issue, open_meeting, restricted)


async def _one(db: AsyncSession, reader: User, ref: str, since: datetime | None = None) -> ResolvedRef:
    [answer] = await resolve_refs(db, reader, [ref], since)
    return answer


def _shape(answer: ResolvedRef) -> dict:
    """Everything an answer says except the ref echoed back."""
    return {k: v for k, v in dataclasses.asdict(answer).items() if k != "ref"}


NOTHING = _shape(ResolvedRef("x"))


@contextmanager
def _as_agent(db_key: ApiKey, agent: User) -> Iterator[None]:
    with acting_principal.bound(acting_principal.resolve(agent, db_key)):
        yield


async def _key_of(db: AsyncSession, user: User) -> ApiKey:
    return (await db.execute(select(ApiKey).where(ApiKey.user_id == user.id))).scalars().first()  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# What a visible ref says
# ---------------------------------------------------------------------------


async def test_visible_refs_carry_url_time_and_changed(db_session: AsyncSession, cast: Cast) -> None:
    reader = cast.world.user("author")
    refs = [f"{P}-1", f"wiki:{P}/release-process", f"meeting:{P}/1", f"meeting:{P}/1#p2", f"{P}-1#1"]
    past = datetime(2020, 1, 1, tzinfo=UTC)
    answers = await resolve_refs(db_session, reader, refs, since=past)
    assert [a.ref for a in answers] == refs
    assert all(a.visible and a.changed is True and a.error is None and a.current is None for a in answers)
    journal_id = await db_session.scalar(
        select(Journal.id).where(Journal.issue_id == cast.open_issue.id, Journal.sequence == 1)
    )
    assert [a.url for a in answers] == [
        f"/issue/{P}-1/",
        f"/projects/{P}/wiki/release-process/",
        f"/projects/{P}/meetings/1/",
        f"/projects/{P}/meetings/1/#p2",
        f"/issue/{P}-1/#journal-{journal_id}",
    ]
    future = datetime.now(UTC) + timedelta(days=1)
    later = await resolve_refs(db_session, reader, refs, since=future)
    assert all(a.visible and a.changed is False for a in later)
    assert all(a.changed is None for a in await resolve_refs(db_session, reader, refs))


async def test_answers_keep_order_and_repeat_duplicates(db_session: AsyncSession, cast: Cast) -> None:
    reader = cast.world.user("author")
    refs = [f"{P}-1", "nonsense", f"{P}-1", f"{P}-999"]
    answers = await resolve_refs(db_session, reader, refs)
    assert [(a.ref, a.visible) for a in answers] == [
        (f"{P}-1", True),
        ("nonsense", False),
        (f"{P}-1", True),
        (f"{P}-999", False),
    ]


async def test_a_naive_since_is_utc(db_session: AsyncSession, cast: Cast) -> None:
    reader = cast.world.user("author")
    assert (await _one(db_session, reader, f"{P}-1", datetime(2020, 1, 1))).changed is True


async def test_texts_that_are_no_ref_answer_an_error_code(db_session: AsyncSession, cast: Cast) -> None:
    reader = cast.world.user("author")
    cases = {
        "ACME": "malformed",
        f"chat:{P}/7#p1": "unknown_type",
        f"meeting:{P}/1#3": "anchor_not_allowed",
        f"metric:{P}/clicks@2026-W48": "unsupported_time",
        "attachment:1": UNSUPPORTED_TYPE,
        "pr:1": UNSUPPORTED_TYPE,
    }
    answers = await resolve_refs(db_session, reader, list(cases))
    assert {a.ref: a.error for a in answers} == cases
    assert not any(a.visible or a.url for a in answers)


async def test_more_refs_than_the_limit_are_refused(db_session: AsyncSession, cast: Cast) -> None:
    reader = cast.world.user("author")
    assert len(await resolve_refs(db_session, reader, [f"{P}-1"] * RESOLVE_REFS_MAX)) == RESOLVE_REFS_MAX
    with pytest.raises(ValidationError):
        await resolve_refs(db_session, reader, [f"{P}-1"] * (RESOLVE_REFS_MAX + 1))


# ---------------------------------------------------------------------------
# Hidden answers like missing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reader", "hidden", "missing"),
    [
        # A private issue of someone else.
        ("member", f"{P}-2", f"{P}-998"),
        # A project the reader is not a member of (private).
        ("outsider", f"{P}-1", f"{P}-998"),
        ("outsider", f"wiki:{P}/release-process", f"wiki:{P}/no-such-page"),
        ("outsider", f"meeting:{P}/1", f"meeting:{P}/99"),
        # No view_wiki.
        ("member", f"wiki:{P}/release-process", f"wiki:{P}/no-such-page"),
        # A restricted meeting the reader is not in, and a passage of it.
        ("member", f"meeting:{P}/2", f"meeting:{P}/99"),
        ("member", f"meeting:{P}/2#p1", f"meeting:{P}/1#p99"),
        # A private note.
        ("member", f"{P}-1#2", f"{P}-1#99"),
        # A project that does not exist at all.
        ("outsider", f"{P}B-1", "NOSUCHKEY-1"),
    ],
)
async def test_a_hidden_ref_answers_like_a_missing_one(
    db_session: AsyncSession, cast: Cast, reader: str, hidden: str, missing: str
) -> None:
    user = cast.world.user(reader)
    hidden_answer, missing_answer = await resolve_refs(db_session, user, [hidden, missing])
    assert _shape(hidden_answer) == _shape(missing_answer) == NOTHING
    # Alone or together, the same answer: nothing is counted across the batch.
    assert _shape(await _one(db_session, user, hidden)) == NOTHING


async def test_the_same_ref_is_visible_to_a_reader_allowed_to_open_it(db_session: AsyncSession, cast: Cast) -> None:
    author = cast.world.user("author")
    for ref in (f"{P}-2", f"meeting:{P}/2", f"meeting:{P}/2#p1", f"{P}-1#2", f"wiki:{P}/release-process"):
        assert (await _one(db_session, author, ref)).visible, ref


async def test_a_passage_anchor_needs_the_passage(db_session: AsyncSession, cast: Cast) -> None:
    author = cast.world.user("author")
    meeting, missing_passage = await resolve_refs(db_session, author, [f"meeting:{P}/1", f"meeting:{P}/1#p99"])
    assert meeting.visible
    assert _shape(missing_passage) == NOTHING


async def test_a_participant_opens_a_restricted_meeting_and_its_passages(db_session: AsyncSession, cast: Cast) -> None:
    participant = cast.world.user("participant")
    assert not (await _one(db_session, participant, f"meeting:{P}/2#p1")).visible
    db_session.add(MeetingParticipant(meeting_id=cast.restricted.id, user_id=participant.id))
    await db_session.flush()
    await sync_access(db_session, cast.restricted)
    await db_session.commit()
    assert (await _one(db_session, participant, f"meeting:{P}/2#p1")).visible


# ---------------------------------------------------------------------------
# Module switches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("module", "ref"), [("wiki", f"wiki:{P}/release-process"), ("meetings", f"meeting:{P}/1#p1")])
async def test_a_switched_off_module_hides_its_items_from_everyone(
    db_session: AsyncSession, cast: Cast, module: str, ref: str
) -> None:
    for reader in ("author", "admin"):
        assert (await _one(db_session, cast.world.user(reader), ref)).visible
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == cast.world.project.id, EnabledModule.name == module)
    )
    await db_session.commit()
    clear_role_cache(db_session)
    for reader in ("author", "admin"):
        assert _shape(await _one(db_session, cast.world.user(reader), ref)) == NOTHING


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


async def test_an_agent_is_bound_by_the_person_it_works_for(db_session: AsyncSession, cast: Cast) -> None:
    """The agent is in the restricted meeting; the person it works for is not."""
    agent = cast.world.user("agent")
    db_session.add(MeetingParticipant(meeting_id=cast.restricted.id, user_id=agent.id))
    await db_session.flush()
    await sync_access(db_session, cast.restricted)
    await db_session.commit()
    refs = [f"meeting:{P}/2", f"meeting:{P}/2#p1"]
    # Without a principal (not an API call) the account's own rights decide.
    assert all(a.visible for a in await resolve_refs(db_session, agent, refs))
    with _as_agent(await _key_of(db_session, agent), agent):
        answers = await resolve_refs(db_session, agent, [*refs, f"meeting:{P}/99"])
    assert [_shape(a) for a in answers] == [NOTHING] * 3


async def test_an_admin_agent_of_a_non_admin_person_holds_no_admin_rights(db_session: AsyncSession, cast: Cast) -> None:
    from specivo.services.api_key_service import ApiKeyService

    agent = ServiceAccountFactory.build(
        login="rfr_admin_agent", status="active", is_admin=True, works_for_id=cast.world.user("outsider").id
    )
    db_session.add(agent)
    await db_session.flush()
    key, _raw = await ApiKeyService().create_key(db_session, agent.id, "rfr-admin-agent")
    await db_session.commit()
    refs = [f"{P}-1", f"wiki:{P}/release-process", f"meeting:{P}/1"]
    assert all(a.visible for a in await resolve_refs(db_session, agent, refs))
    with _as_agent(key, agent):
        assert [_shape(a) for a in await resolve_refs(db_session, agent, refs)] == [NOTHING] * 3


# ---------------------------------------------------------------------------
# Cross-project refs and key aliases
# ---------------------------------------------------------------------------


async def test_cross_project_refs(db_session: AsyncSession, cast: Cast) -> None:
    scoped_less = cast.world.user("author")  # Editor in RFR only
    refs = [f"{P}B-1", f"wiki:{P}B/other-home"]
    assert [_shape(a) for a in await resolve_refs(db_session, scoped_less, refs)] == [NOTHING] * 2
    admin = cast.world.user("admin")
    answers = await resolve_refs(db_session, admin, refs)
    assert [a.url for a in answers] == [f"/issue/{P}B-1/", f"/projects/{P}B/wiki/other-home/"]


async def test_a_renamed_project_answers_to_its_old_key(db_session: AsyncSession, cast: Cast) -> None:
    admin = cast.world.user("admin")
    await ProjectService().rename(db_session, cast.world.project, "RFRNEW", None, admin)
    await db_session.commit()
    old = [f"{P}-1", f"wiki:{P}/release-process", f"meeting:{P}/1#p1", f"{P}-1#1"]
    author = cast.world.user("author")
    answers = await resolve_refs(db_session, author, old)
    assert [a.current for a in answers] == [
        "RFRNEW-1",
        "wiki:RFRNEW/release-process",
        "meeting:RFRNEW/1#p1",
        "RFRNEW-1#1",
    ]
    assert all(a.visible for a in answers)
    # The current key needs no correction; an outsider learns nothing of the rename.
    assert (await _one(db_session, author, "RFRNEW-1")).current is None
    outsider = cast.world.user("outsider")
    assert [_shape(a) for a in await resolve_refs(db_session, outsider, old)] == [NOTHING] * 4


async def test_a_current_key_wins_over_another_projects_retired_key(db_session: AsyncSession, cast: Cast) -> None:
    from specivo.services.project_keys import resolve_project_keys

    world = cast.world
    await ProjectService().rename(db_session, world.other, "RFRC", None, world.user("admin"))
    await db_session.commit()
    # A new project takes the retired key.
    newcomer = ProjectFactory.build(key=f"{P}B", identifier="rfr-newcomer", name="Newcomer")
    db_session.add(newcomer)
    await db_session.commit()
    keys = await resolve_project_keys(db_session, [f"{P}B", "rfrc", "NOSUCH"])
    assert {k: v.id for k, v in keys.items()} == {f"{P}B": newcomer.id, "RFRC": world.other.id}
    assert (await ProjectService().get_by_key(db_session, f"{P}B")).id == newcomer.id


async def test_a_moved_issue_answers_to_its_old_key(db_session: AsyncSession, cast: Cast) -> None:
    db_session.add(IssueRefAlias(issue_id=cast.open_issue.id, old_project_key="RFROLD", old_sequence_number=7))
    await db_session.commit()
    answer = await _one(db_session, cast.world.user("author"), "RFROLD-7")
    assert answer.visible and answer.current == f"{P}-1"
    assert _shape(await _one(db_session, cast.world.user("outsider"), "RFROLD-7")) == NOTHING


async def test_a_renamed_page_answers_to_its_old_slug(db_session: AsyncSession, cast: Cast) -> None:
    author = cast.world.user("author")
    service = WikiService()
    page, _ = await service.get_page(db_session, cast.world.project.id, "release-process")
    await service.rename_page(db_session, page.id, "Shipping Process", page.lock_version, author)
    await db_session.commit()
    answer = await _one(db_session, author, f"wiki:{P}/release-process")
    assert answer.visible and answer.current == f"wiki:{P}/shipping-process"


# ---------------------------------------------------------------------------
# Statements per batch
# ---------------------------------------------------------------------------


def _batch(n: int) -> list[str]:
    refs: list[str] = []
    for i in range(1, n + 1):
        refs += [f"{P}-{i}", f"{P}-1#{i}", f"wiki:{P}/page-{i}", f"meeting:{P}/{i}", f"meeting:{P}/1#p{i}"]
    return refs


@pytest.mark.parametrize("reader", ["author", "member", "outsider", "admin"])
async def test_a_batch_costs_the_same_statements_whatever_its_size(
    db_session: AsyncSession, cast: Cast, reader: str
) -> None:
    user = cast.world.user(reader)
    await resolve_refs(db_session, user, _batch(1))  # warm the per-session caches
    counts = []
    for n in (2, 20):
        clear_role_cache(db_session)
        with recorded_statements(db_session) as statements:
            await resolve_refs(db_session, user, _batch(n))
        counts.append(len(statements))
    assert counts[0] == counts[1], counts
    # Keys, one per item type and anchor kind, and the permission reads behind them (memberships,
    # roles, module switches): about twenty for a reader with access, whatever the batch.
    assert counts[0] <= 22, counts


@pytest.mark.parametrize(
    ("reader", "hidden", "missing"),
    [
        (
            "member",
            [f"{P}-2", f"meeting:{P}/2#p1", f"wiki:{P}/release-process"],
            [f"{P}-998", f"meeting:{P}/99#p1", f"wiki:{P}/no-such-page"],
        ),
        # Someone else's private note against a note that does not exist.
        ("member", [f"{P}-1#2"], [f"{P}-1#99"]),
        # A project the reader may not see against a key that names no project.
        ("outsider", [f"wiki:{P}B/other-home"], ["wiki:NOSUCHKEY/other-home"]),
        ("outsider", [f"meeting:{P}/1"], ["meeting:NOSUCHKEY/1"]),
        ("outsider", [f"{P}B-1"], ["NOSUCHKEY-1"]),
    ],
)
async def test_hidden_and_missing_refs_cost_the_same_statements(
    db_session: AsyncSession, cast: Cast, reader: str, hidden: list[str], missing: list[str]
) -> None:
    user = cast.world.user(reader)
    await resolve_refs(db_session, user, missing)  # warm the per-session caches
    counts = []
    for refs in (hidden, missing):
        clear_role_cache(db_session)
        with recorded_statements(db_session) as statements:
            answers = await resolve_refs(db_session, user, refs)
        assert [_shape(a) for a in answers] == [NOTHING] * len(refs)
        counts.append(len(statements))
    assert counts[0] == counts[1], counts


async def test_wiki_comment_anchors(db_session: AsyncSession, cast: Cast) -> None:
    from specivo.models.wiki import WikiPage

    author, manager = cast.world.user("author"), cast.world.user("manager")
    page_id = await db_session.scalar(select(WikiPage.id).where(WikiPage.slug == "release-process"))
    db_session.add_all(
        [
            Journal(
                wiki_page_id=page_id, project_id=cast.world.project.id, user_id=author.id, notes="Open", sequence=1
            ),
            Journal(
                wiki_page_id=page_id,
                project_id=cast.world.project.id,
                user_id=author.id,
                notes="Private",
                sequence=2,
                is_private=True,
            ),
        ]
    )
    await db_session.commit()
    refs = [f"wiki:{P}/release-process#1", f"wiki:{P}/release-process#2", f"wiki:{P}/release-process#9"]
    mine = await resolve_refs(db_session, author, refs)
    assert [a.visible for a in mine] == [True, True, False]
    assert mine[0].url == f"/projects/{P}/wiki/release-process/"
    # The manager holds every permission; meeting_only reads the wiki but not private notes.
    assert [a.visible for a in await resolve_refs(db_session, manager, refs)] == [True, True, False]
    wiki_reader = await resolve_refs(db_session, cast.world.user("meeting_only"), refs)
    assert wiki_reader[0].visible
    assert _shape(wiki_reader[1]) == _shape(wiki_reader[2]) == NOTHING
    # After a rename the anchor carries over to the current ref.
    await ProjectService().rename(db_session, cast.world.project, "RFRNEW", None, cast.world.user("admin"))
    await db_session.commit()
    assert (await _one(db_session, author, refs[0])).current == "wiki:RFRNEW/release-process#1"


async def test_updated_at_follows_the_item(db_session: AsyncSession, cast: Cast) -> None:
    author = cast.world.user("author")
    before = await _one(db_session, author, f"{P}-1")
    await db_session.execute(
        update(Issue).where(Issue.id == cast.open_issue.id).values(updated_at=datetime(2030, 1, 1, tzinfo=UTC))
    )
    await db_session.commit()
    after = await _one(db_session, author, f"{P}-1", since=before.updated_at)
    assert after.updated_at == datetime(2030, 1, 1, tzinfo=UTC) and after.changed is True
