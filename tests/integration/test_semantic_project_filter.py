"""Semantic search limits its candidates by the embedding's copy of the project; the live owner still decides.

Every embedding carries its chunk's project (``chunk_embeddings.project_id``),
set by a trigger on insert and moved with the chunk. Semantic search reads
candidates from the reader's projects only, either exactly (few chunks) or
through the HNSW index filtered by project (``search_semantic_scan``). The
copy is a prefilter: each hit is still checked against its owner as it is now.

Each visibility rule is checked through both ways (``mode``):

- a private issue of someone else, a private note, a page of a project whose
  wiki the reader cannot view, a page in the trash, a page of a project with
  the wiki module off (administrators included), another project's issue;
- a project-limited API key, and an agent working for a person who sees less
  than the agent;
- an embedding whose project copy is stale (its issue moved away) is not
  shown in its old project; after a move through the chunks, the copy
  follows and the issue is found in its new project.

The triggers themselves: the copy is set from the chunk whatever the writer
gives, follows the chunk's project, and a partition created after the
migration has the trigger and the project index.

Rows are inserted with plain SQL, so no indexing events fire; the query
embedding is a fixed vector.
"""

from __future__ import annotations

import math
import random
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.search import vectors
from specivo.services import acting_principal
from specivo.services import search_semantic_scan as scan_module
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.embedding_service import EmbeddingService
from specivo.services.search_service import SearchService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.integration.vector_index_helpers import private_index_scans
from tests.integration.vector_storage import ensure_storage

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DIMS = 384
MODES = ("exact", "index")


def _unit(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


def _near_axis(rng: random.Random) -> str:
    vec = _unit([(1.0 if i == 0 else 0.0) + rng.gauss(0.0, 0.05) for i in range(DIMS)])
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


@dataclass
class World:
    model: EmbeddingModel
    admin: User
    viewer: User
    person: User
    agent: User
    a: Project
    b: Project
    c: Project
    lookups: dict[str, int]
    #: Each named item: its result type and id.
    items: dict[str, tuple[str, int]] = field(default_factory=dict)
    rng: random.Random = field(default_factory=lambda: random.Random(41))


async def _member(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """The viewer reads A and C (wiki module off), not B. An agent of A and B works for a person of A."""
    status = StatusFactory.build(name="Vpf New")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Vpf Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name="Vpf Normal")
    admin = AdminUserFactory.build(login="vpf_admin", status="active")
    viewer = UserFactory.build(login="vpf_viewer", status="active")
    person = UserFactory.build(login="vpf_person", status="active")
    a = ProjectFactory.build(key="VPFA", identifier="vpf-a", is_public=False, modules=("issue_tracking", "wiki"))
    b = ProjectFactory.build(key="VPFB", identifier="vpf-b", is_public=False, modules=("issue_tracking", "wiki"))
    c = ProjectFactory.build(key="VPFC", identifier="vpf-c", is_public=False, modules=("issue_tracking",))
    db_session.add_all([tracker, priority, admin, viewer, person, a, b, c])
    await db_session.flush()
    agent = ServiceAccountFactory.build(login="vpf_agent", status="active", works_for_id=person.id)
    db_session.add(agent)
    role = Role(name="Vpf Reader", permissions=["view_issues", "view_wiki"], builtin=0, issues_visibility="default")
    db_session.add(role)
    await db_session.flush()
    for user, projects in ((viewer, (a, c)), (person, (a,)), (agent, (a, b))):
        for project in projects:
            await _member(db_session, user, project, role)

    await db_session.execute(update(EmbeddingModel).where(EmbeddingModel.is_default.is_(True)).values(is_default=False))
    model = EmbeddingModel(name="vpf-mock", provider="mock", model_name="mock-384", dimensions=DIMS, is_default=True)
    db_session.add(model)
    await db_session.commit()
    await ensure_storage(db_session, model)

    axis = _unit([1.0] + [0.0] * (DIMS - 1))

    async def fixed_embedding(self, text_: str, model_: EmbeddingModel, intent: str = "passage") -> list[float]:
        return axis

    monkeypatch.setattr(EmbeddingService, "generate_embedding", fixed_embedding)
    w = World(
        model=model,
        admin=admin,
        viewer=viewer,
        person=person,
        agent=agent,
        a=a,
        b=b,
        c=c,
        lookups={"tracker": tracker.id, "status": status.id, "priority": priority.id, "author": admin.id},
    )
    await _content(db_session, w)
    yield w


async def _embed(db: AsyncSession, w: World, source_type: str, entity_id: int, project: Project) -> int:
    """A search source with one embedded chunk; the chunk id."""
    source_id = (
        await db.execute(
            text("INSERT INTO search_sources (source_type, entity_id, project_id) VALUES (:t, :e, :p) RETURNING id"),
            {"t": source_type, "e": entity_id, "p": project.id},
        )
    ).scalar_one()
    chunk_id = (
        await db.execute(
            text("INSERT INTO search_chunks (source_id, chunk_index, content) VALUES (:s, 0, :c) RETURNING id"),
            {"s": source_id, "c": f"Vpf {source_type} {entity_id}"},
        )
    ).scalar_one()
    await db.execute(
        text("INSERT INTO chunk_embeddings (chunk_id, model_id, embedding) VALUES (:c, :m, CAST(:v AS halfvec))"),
        {"c": chunk_id, "m": w.model.id, "v": _near_axis(w.rng)},
    )
    return int(chunk_id)


async def _issue(db: AsyncSession, w: World, name: str, project: Project, *, private: bool = False) -> int:
    seq = sum(1 for kind, _ in w.items.values() if kind == "issue") + 1
    issue_id = (
        await db.execute(
            text(
                "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
                " author_id, subject, is_private, lock_version)"
                " VALUES (:p, :k, :n, :t, :s, :pr, :a, :subj, :private, 1) RETURNING id"
            ),
            {
                "p": project.id,
                "k": project.key,
                "n": seq,
                "t": w.lookups["tracker"],
                "s": w.lookups["status"],
                "pr": w.lookups["priority"],
                "a": w.lookups["author"],
                "subj": f"Vpf {name}",
                "private": private,
            },
        )
    ).scalar_one()
    await _embed(db, w, "issue", issue_id, project)
    w.items[name] = ("issue", int(issue_id))
    return int(issue_id)


async def _note(db: AsyncSession, w: World, name: str, issue_id: int, project: Project, *, private: bool) -> None:
    journal_id = (
        await db.execute(
            text(
                "INSERT INTO journals (issue_id, project_id, user_id, notes, is_private, sequence, created_at)"
                " VALUES (:i, :p, :u, :n, :private, :seq, now()) RETURNING id"
            ),
            {
                "i": issue_id,
                "p": project.id,
                "u": w.lookups["author"],
                "n": f"Vpf note {name}",
                "private": private,
                "seq": len(w.items) + 1,
            },
        )
    ).scalar_one()
    await _embed(db, w, "journal", journal_id, project)
    w.items[name] = ("comment", int(journal_id))


async def _page(db: AsyncSession, w: World, name: str, project: Project, *, trashed: bool = False) -> None:
    wiki_id = (
        await db.execute(text("SELECT id FROM wikis WHERE project_id = :p"), {"p": project.id})
    ).scalar_one_or_none()
    if wiki_id is None:
        wiki_id = (
            await db.execute(text("INSERT INTO wikis (project_id) VALUES (:p) RETURNING id"), {"p": project.id})
        ).scalar_one()
    page_id = (
        await db.execute(
            text(
                "INSERT INTO wiki_pages (wiki_id, title, slug, deleted_at)"
                " VALUES (:w, :t, :s, CASE WHEN :trashed THEN now() END) RETURNING id"
            ),
            {"w": wiki_id, "t": f"Vpf {name}", "s": f"vpf-{name}", "trashed": trashed},
        )
    ).scalar_one()
    await _embed(db, w, "wiki_page", page_id, project)
    w.items[name] = ("wiki", int(page_id))


async def _content(db: AsyncSession, w: World) -> None:
    a_open = await _issue(db, w, "a_open", w.a)
    await _issue(db, w, "a_private", w.a, private=True)
    await _note(db, w, "a_note", a_open, w.a, private=False)
    await _note(db, w, "a_note_private", a_open, w.a, private=True)
    await _page(db, w, "a_page", w.a)
    await _page(db, w, "a_trashed", w.a, trashed=True)
    await _issue(db, w, "b_issue", w.b)
    await _page(db, w, "b_page", w.b)
    await _issue(db, w, "c_issue", w.c)
    await _page(db, w, "c_page", w.c)
    # An issue of B whose embedding still says A: a stale copy. The triggers never leave one, so this
    # writes it with triggers off (replica role), to prove the live owner check does not rely on the copy.
    moved = await _issue(db, w, "moved", w.b)
    await db.execute(text("SET LOCAL session_replication_role = replica"))
    await db.execute(
        text(
            "UPDATE chunk_embeddings ce SET project_id = :a FROM search_chunks sc JOIN search_sources ss"
            " ON ss.id = sc.source_id WHERE ce.chunk_id = sc.id AND ss.source_type = 'issue' AND ss.entity_id = :i"
        ),
        {"a": w.a.id, "i": moved},
    )
    await db.execute(text("SET LOCAL session_replication_role = origin"))
    await db.commit()


@contextmanager
def _mode(mode: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patch:
        if mode == "index":
            patch.setattr(scan_module, "SEMANTIC_EXACT_MAX_CHUNKS", 0)
        yield


async def _found(db: AsyncSession, w: World, user: User, mode: str, monkeypatch: pytest.MonkeyPatch, **kw) -> set[str]:
    """The names of the items *user*'s semantic search finds, in *mode*."""
    with _mode(mode, monkeypatch):
        async with private_index_scans(db, w.model):
            results, _, _ = await SearchService().semantic_search(
                db, "vpf query", user, limit=50, skip_count=True, resolve_identifiers=False, **kw
            )
    by_key = {key: name for name, key in w.items.items()}
    found = {by_key[(r.result_type, r.id)] for r in results if (r.result_type, r.id) in by_key}
    assert len(found) == len(results), "a result that is none of the test's items"
    return found


# ---------------------------------------------------------------------------
# Visibility: the live owner decides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
async def test_a_member_sees_only_what_they_may(
    db_session: AsyncSession, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = await _found(db_session, world, world.viewer, mode, monkeypatch)
    # Not: someone else's private issue, a private note, a trashed page, a page of a project with the wiki
    # module off, anything of B, nor B's issue whose embedding still says A.
    assert found == {"a_open", "a_note", "a_page", "c_issue"}


@pytest.mark.parametrize("mode", MODES)
async def test_a_project_search_of_a_project_the_reader_cannot_see_finds_nothing(
    db_session: AsyncSession, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _found(db_session, world, world.viewer, mode, monkeypatch, project_id=world.b.id) == set()
    found = await _found(db_session, world, world.viewer, mode, monkeypatch, project_id=world.a.id)
    assert found == {"a_open", "a_note", "a_page"}


@pytest.mark.parametrize("mode", MODES)
async def test_an_administrator_never_gets_trashed_pages_or_pages_of_a_wiki_switched_off(
    db_session: AsyncSession, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    every = set(world.items) - {"a_trashed", "c_page"}
    assert await _found(db_session, world, world.admin, mode, monkeypatch) == every
    # Limited to A (a project search, so filtered by project): B's issue with a stale A copy stays out.
    found = await _found(db_session, world, world.admin, mode, monkeypatch, project_id=world.a.id)
    assert found == {"a_open", "a_private", "a_note", "a_note_private", "a_page"}


@pytest.mark.parametrize("mode", MODES)
async def test_a_trashed_wiki_page_is_never_a_semantic_hit(
    db_session: AsyncSession, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page in the trash keeps its chunks until it is purged; no reader, administrators included, gets it."""
    for reader in (world.viewer, world.person, world.admin):
        assert "a_trashed" not in await _found(db_session, world, reader, mode, monkeypatch)
        found = await _found(db_session, world, reader, mode, monkeypatch, project_id=world.a.id)
        assert "a_trashed" not in found
        assert "a_page" in found


@pytest.mark.parametrize("mode", MODES)
async def test_a_project_limited_key_reaches_its_projects_only(
    db_session: AsyncSession, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with bound_scope(ProjectScope(frozenset({world.a.id}))):
        found = await _found(db_session, world, world.admin, mode, monkeypatch)
    assert found == {"a_open", "a_private", "a_note", "a_note_private", "a_page"}
    with bound_scope(ProjectScope(frozenset())):
        assert await _found(db_session, world, world.admin, mode, monkeypatch) == set()


@pytest.mark.parametrize("mode", MODES)
async def test_an_agent_reads_only_what_its_person_may(
    db_session: AsyncSession, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent is a member of A and B, its person of A only: nothing of B."""
    assert {"b_issue", "b_page", "moved"} <= await _found(db_session, world, world.agent, mode, monkeypatch)
    principal = acting_principal.ActingPrincipal(actor_id=world.agent.id, on_behalf_of_id=world.person.id)
    with acting_principal.bound(principal):
        found = await _found(db_session, world, world.agent, mode, monkeypatch)
    assert found == {"a_open", "a_note", "a_page"}


# ---------------------------------------------------------------------------
# The project copy follows the chunk
# ---------------------------------------------------------------------------


async def _embedding_project(db: AsyncSession, w: World, name: str) -> int:
    kind, entity_id = w.items[name]
    source_type = {"issue": "issue", "wiki": "wiki_page", "comment": "journal"}[kind]
    return int(
        (
            await db.execute(
                text(
                    "SELECT ce.project_id FROM chunk_embeddings ce JOIN search_chunks sc ON sc.id = ce.chunk_id"
                    " JOIN search_sources ss ON ss.id = sc.source_id"
                    " WHERE ss.source_type = :t AND ss.entity_id = :e AND ce.model_id = :m"
                ),
                {"t": source_type, "e": entity_id, "m": w.model.id},
            )
        ).scalar_one()
    )


async def test_the_copy_is_set_from_the_chunk_whatever_the_writer_gives(db_session: AsyncSession, world: World) -> None:
    issue_id = await _issue(db_session, world, "late", world.a)
    kind, _ = world.items["late"]
    chunk_id = (
        await db_session.execute(
            text(
                "SELECT sc.id FROM search_chunks sc JOIN search_sources ss ON ss.id = sc.source_id"
                " WHERE ss.source_type = 'issue' AND ss.entity_id = :i"
            ),
            {"i": issue_id},
        )
    ).scalar_one()
    await db_session.execute(
        text("DELETE FROM chunk_embeddings WHERE chunk_id = :c"),
        {"c": chunk_id},
    )
    await db_session.execute(
        text(
            "INSERT INTO chunk_embeddings (chunk_id, model_id, project_id, embedding)"
            " VALUES (:c, :m, :wrong, CAST(:v AS halfvec))"
        ),
        {"c": chunk_id, "m": world.model.id, "wrong": world.b.id, "v": _near_axis(world.rng)},
    )
    assert kind == "issue"
    assert await _embedding_project(db_session, world, "late") == world.a.id
    # An update of the copy is derived from the chunk too.
    await db_session.execute(
        text("UPDATE chunk_embeddings SET project_id = :wrong WHERE chunk_id = :c"),
        {"wrong": world.b.id, "c": chunk_id},
    )
    assert await _embedding_project(db_session, world, "late") == world.a.id
    # Through the store's own writer too.
    await vectors.upsert(db_session, world.model.id, chunk_id, [1.0] + [0.0] * (DIMS - 1), replace=True)
    assert await _embedding_project(db_session, world, "late") == world.a.id


@pytest.mark.parametrize("mode", MODES)
async def test_a_moved_issue_is_found_in_its_new_project_and_not_in_its_old_one(
    db_session: AsyncSession, world: World, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Moving the source rewrites its chunks (as ``search_index_service`` does), and the embeddings follow."""
    _, issue_id = world.items["c_issue"]
    await db_session.execute(text("UPDATE issues SET project_id = :b WHERE id = :i"), {"b": world.b.id, "i": issue_id})
    source = "SELECT id FROM search_sources WHERE source_type = 'issue' AND entity_id = :i"
    await db_session.execute(
        text(f"UPDATE search_sources SET project_id = :b WHERE id = ({source})"), {"b": world.b.id, "i": issue_id}
    )
    await db_session.execute(
        text(f"UPDATE search_chunks SET content = content WHERE source_id = ({source})"), {"i": issue_id}
    )
    assert await _embedding_project(db_session, world, "c_issue") == world.b.id

    assert "c_issue" not in await _found(db_session, world, world.viewer, mode, monkeypatch)
    assert "c_issue" in await _found(db_session, world, world.admin, mode, monkeypatch, project_id=world.b.id)


async def test_a_partition_created_after_the_migration_has_the_trigger_and_the_project_index(
    db_session: AsyncSession, world: World
) -> None:
    partition = vectors.CHUNKS.partition(world.model.id)
    triggers = set(
        (
            await db_session.execute(
                text("SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:p AS regclass) AND NOT tgisinternal"),
                {"p": partition},
            )
        ).scalars()
    )
    assert "trg_chunk_embeddings_project" in triggers
    index = (
        await db_session.execute(
            text(
                "SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i"
                " JOIN pg_inherits h ON h.inhrelid = i.indexrelid WHERE i.indrelid = CAST(:p AS regclass)"
                " AND h.inhparent = to_regclass('ix_chunk_embeddings_project_id')"
            ),
            {"p": partition},
        )
    ).scalar_one()
    assert "(project_id)" in index
