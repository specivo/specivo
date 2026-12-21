"""Replacing the embedding model: building, active, retired; the file fingerprint; dual-write and cutover.

- While a model is building, search ranks the default model's vectors only, and
  new chunks get a vector from both (planted vectors rank the two models
  differently, so a mixed query would show).
- Activation switches search in the caller's transaction, retires the old
  model, copies decided suggestions, and is refused until the check passes.
- Files changed under a registered model make embedding refuse with the
  fingerprint error; the stored vectors stay.
- An interrupted backfill of a building model resumes and ends with one
  vector per chunk.
- Registration, rebuild and drop refuse what they must; the grace period
  decides which retired models are dropped.
- ``project_embedding_configs`` is gone.

Vectors are planted with :func:`specivo.search.vectors.upsert`, and the query
vector is fixed per model, so each model's ranking is known in advance.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.link_suggestion import METHOD_EMBEDDING, STATUS_DISMISSED, EntitySuggestion
from specivo.models.project import Project
from specivo.models.search import EmbeddingModel, SearchChunk
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.search import vectors
from specivo.services import embedding_fingerprint, embedding_model_drop
from specivo.services import embedding_model_lifecycle as lifecycle
from specivo.services.embedding_fingerprint import FilesState
from specivo.services.embedding_service import EmbeddingService, write_targets
from specivo.services.search_service import SearchService
from specivo.services.security_audit_service import AuditEvent
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DIMS = 8
#: A vector no planted query is near: fills the chunks other tests left, so the build check can pass.
FILLER = [0.0] * (DIMS - 1) + [1.0]


def _axis(i: int) -> list[float]:
    vec = [0.0] * DIMS
    vec[i] = 1.0
    return vec


@dataclass
class World:
    admin: User
    project: Project
    lookups: dict[str, int]
    #: The query vector each model returns, by model name.
    queries: dict[str, list[float]] = field(default_factory=dict)
    seq: int = 0


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    status = StatusFactory.build(name="Eml New")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Eml Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name="Eml Normal")
    admin = AdminUserFactory.build(login="eml_admin", status="active")
    project = ProjectFactory.build(key="EML", identifier="eml", is_public=False)
    db_session.add_all([tracker, priority, admin, project])
    await db_session.flush()
    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    w = World(admin=admin, project=project, lookups={"t": tracker.id, "s": status.id, "pr": priority.id, "a": admin.id})

    async def fixed(self: Any, text_: str, model_: EmbeddingModel, intent: str = "passage") -> list[float]:
        return w.queries.get(model_.name, FILLER)

    monkeypatch.setattr(EmbeddingService, "generate_embedding", fixed)
    yield w


async def _model(db: AsyncSession, name: str, *, state: str = "active", default: bool = False) -> EmbeddingModel:
    model = EmbeddingModel(
        name=name, provider="mock", model_name=f"{name}-{DIMS}", dimensions=DIMS, is_default=default, state=state
    )
    db.add(model)
    await db.flush()
    await vectors.ensure_model_storage(db, model)
    return model


async def _issue(db: AsyncSession, world: World, subject: str, *, project: Project | None = None) -> tuple[int, int]:
    """An issue with one search chunk, written with plain SQL (no indexing event); ``(issue id, chunk id)``."""
    project = project if project is not None else world.project
    world.seq += 1
    issue_id = (
        await db.execute(
            text(
                "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
                " author_id, subject, lock_version) VALUES (:p, :k, :n, :t, :s, :pr, :a, :subj, 1) RETURNING id"
            ),
            {"p": project.id, "k": project.key, "n": world.seq, "subj": subject, **world.lookups},
        )
    ).scalar_one()
    source_id = (
        await db.execute(
            text(
                "INSERT INTO search_sources (source_type, entity_id, project_id) VALUES ('issue', :e, :p) RETURNING id"
            ),
            {"e": issue_id, "p": project.id},
        )
    ).scalar_one()
    chunk_id = (
        await db.execute(
            text("INSERT INTO search_chunks (source_id, chunk_index, content) VALUES (:s, 0, :c) RETURNING id"),
            {"s": source_id, "c": subject},
        )
    ).scalar_one()
    return issue_id, chunk_id


async def _fill_missing(db: AsyncSession, model: EmbeddingModel) -> None:
    """Give every chunk without a vector of *model* the filler vector (the chunks other tests left)."""
    rows = (await db.execute(select(SearchChunk.id).where(vectors.lacks_embedding(model.id)))).scalars().all()
    await vectors.upsert_many(db, model.id, [(chunk_id, FILLER) for chunk_id in rows], replace=False)


async def _ranked(db: AsyncSession, user: User, *ids: int) -> list[int]:
    """The semantic ranking of the issues *ids* (other issues left out)."""
    results, _, _ = await SearchService().semantic_search(
        db, "planted", user, limit=50, skip_count=True, resolve_identifiers=False
    )
    return [r.id for r in results if r.id in ids]


async def _audit(db: AsyncSession, event: AuditEvent, model_id: int) -> list[dict]:
    rows = await db.execute(
        select(SecurityAuditLog.details)
        .where(SecurityAuditLog.event_type == event.value, SecurityAuditLog.resource_id == model_id)
        .order_by(SecurityAuditLog.id)
    )
    return [d for (d,) in rows]


@dataclass
class Pair:
    """A default model and a building one, with issues A and B ranked oppositely by the two."""

    old: EmbeddingModel
    new: EmbeddingModel
    a: int
    b: int


@pytest_asyncio.fixture
async def pair(db_session: AsyncSession, world: World) -> Pair:
    old = await _model(db_session, "eml-old", default=True)
    new = await _model(db_session, "eml-new", state="building")
    a, chunk_a = await _issue(db_session, world, "Alpha planted")
    b, chunk_b = await _issue(db_session, world, "Beta planted")
    # The old model puts A next to the query, the new one B; each query is the model's own axis 0.
    world.queries.update({"eml-old": _axis(0), "eml-new": _axis(0)})
    await vectors.upsert(db_session, old.id, chunk_a, _axis(0))
    await vectors.upsert(db_session, old.id, chunk_b, _axis(1))
    await vectors.upsert(db_session, new.id, chunk_a, _axis(1))
    await vectors.upsert(db_session, new.id, chunk_b, _axis(0))
    return Pair(old, new, a, b)


# ---------------------------------------------------------------------------
# Dual-write while building
# ---------------------------------------------------------------------------


async def test_while_building_search_uses_the_default_only_and_new_chunks_get_both(
    db_session: AsyncSession, world: World, pair: Pair
) -> None:
    assert await _ranked(db_session, world.admin, pair.a, pair.b) == [pair.a, pair.b]
    assert [m.id for m in await write_targets(db_session)] == [pair.old.id, pair.new.id]

    issue_c, chunk_c = await _issue(db_session, world, "Gamma written later")
    written = await EmbeddingService().embed_pending(db_session, [("issue", issue_c)])

    assert written == 2
    for model in (pair.old, pair.new):
        lacking = (
            select(func.count())
            .select_from(SearchChunk)
            .where(SearchChunk.id == chunk_c, vectors.lacks_embedding(model.id))
        )
        assert await db_session.scalar(lacking) == 0
    # A retired model is not written.
    pair.new.state = "retired"
    await db_session.flush()
    assert [m.id for m in await write_targets(db_session)] == [pair.old.id]


async def test_activation_switches_search_retires_the_old_model_and_keeps_dismissals(
    db_session: AsyncSession, world: World, pair: Pair
) -> None:
    db_session.add(
        EntitySuggestion(
            project_id=world.project.id,
            model_id=pair.old.id,
            source_issue_id=pair.a,
            target_issue_id=pair.b,
            score=0.9,
            status="dismissed",
        )
    )
    # The new model already suggests the pair (e.g. it was the default before): the dismissal wins.
    db_session.add(
        EntitySuggestion(
            project_id=world.project.id,
            model_id=pair.new.id,
            source_issue_id=pair.a,
            target_issue_id=pair.b,
            score=0.8,
            status="suggested",
        )
    )
    await _fill_missing(db_session, pair.new)
    assert (await lifecycle.check(db_session, pair.new)).ready

    new, previous = await lifecycle.activate(db_session, pair.new.id, world.admin)

    assert previous is not None and previous.id == pair.old.id
    assert (new.state, new.is_default, new.activated_at is not None) == ("active", True, True)
    assert (previous.state, previous.is_default, previous.retired_at is not None) == ("retired", False, True)
    # The same transaction already ranks with the new model only: B first.
    assert await _ranked(db_session, world.admin, pair.a, pair.b) == [pair.b, pair.a]
    copied = await db_session.scalar(
        select(EntitySuggestion.status).where(
            EntitySuggestion.model_id == new.id, EntitySuggestion.source_issue_id == pair.a
        )
    )
    assert copied == "dismissed"
    [activated] = await _audit(db_session, AuditEvent.EMBEDDING_MODEL_ACTIVATED, new.id)
    assert (activated["previous_model_id"], activated["suggestions_copied"]) == (pair.old.id, 1)
    [retired] = await _audit(db_session, AuditEvent.EMBEDDING_MODEL_RETIRED, pair.old.id)
    assert retired["replaced_by"] == new.id
    # The old model's vectors stay for the grace period (a rollback needs them).
    assert await vectors.count_embeddings(db_session, pair.old.id) >= 2


async def test_activation_copies_a_cross_project_dismissal(db_session: AsyncSession, world: World, pair: Pair) -> None:
    other = ProjectFactory.build(key="EMLOTHER")
    db_session.add(other)
    await db_session.flush()
    target, _ = await _issue(db_session, world, "Cross-project match", project=other)
    decided_at = datetime.now(UTC)
    db_session.add(
        EntitySuggestion(
            project_id=world.project.id,
            target_project_id=other.id,
            model_id=pair.old.id,
            method=METHOD_EMBEDDING,
            source_issue_id=pair.a,
            target_issue_id=target,
            score=0.9,
            status=STATUS_DISMISSED,
            decided_by_id=world.admin.id,
            decided_at=decided_at,
        )
    )
    await _fill_missing(db_session, pair.new)

    await lifecycle.activate(db_session, pair.new.id, world.admin)

    copied = await db_session.scalar(select(EntitySuggestion).where(EntitySuggestion.model_id == pair.new.id))
    assert copied is not None
    assert (copied.project_id, copied.target_project_id) == (world.project.id, other.id)
    assert (copied.source_issue_id, copied.target_issue_id) == (pair.a, target)
    assert (copied.method, copied.score, copied.status) == (METHOD_EMBEDDING, 0.9, STATUS_DISMISSED)
    assert (copied.decided_by_id, copied.decided_at) == (world.admin.id, decided_at)


async def test_activation_is_refused_until_the_check_passes(db_session: AsyncSession, world: World, pair: Pair) -> None:
    await _issue(db_session, world, "Delta not embedded yet")

    with pytest.raises(AppError) as refused:
        await lifecycle.activate(db_session, pair.new.id, world.admin)
    assert refused.value.code == "embedding_model_not_ready"
    assert "chunks_missing" in refused.value.details["problems"]

    # The default model is not "building": activating it again is refused too.
    with pytest.raises(AppError) as again:
        await lifecycle.activate(db_session, pair.old.id, world.admin)
    assert "not_building" in again.value.details["problems"]
    await db_session.refresh(pair.old)
    assert (pair.old.is_default, pair.old.state) == (True, "active")


async def test_a_model_without_its_index_is_not_ready(db_session: AsyncSession, world: World) -> None:
    await _model(db_session, "eml-default", default=True)
    building = EmbeddingModel(
        name="eml-noindex", provider="mock", model_name="eml-noindex", dimensions=DIMS, state="building"
    )
    db_session.add(building)
    await db_session.flush()
    await vectors.ensure_model_storage(db_session, building, defer_index=True)
    await _fill_missing(db_session, building)

    result = await lifecycle.check(db_session, building)

    assert result.problems == ["index_missing"]
    assert result.indexes == {"chunk_embeddings": False, "entity_vectors": False}


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


def _files(root: Path, name: str) -> tuple[Path, Path]:
    folder = root / name
    folder.mkdir(parents=True)
    onnx, tokenizer = folder / f"{name}.onnx", folder / "tokenizer.json"
    onnx.write_bytes(b"onnx weights v1" * 64)
    tokenizer.write_text('{"model": "wordpiece"}')
    return onnx, tokenizer


def _expected_fingerprint(*paths: Path) -> str:
    outer = hashlib.sha256()
    for path in paths:
        inner = hashlib.sha256(path.read_bytes()).hexdigest()
        outer.update(f"{path.name}\0{path.stat().st_size}\0{inner}\0".encode())
    return outer.hexdigest()


async def test_changed_model_files_are_refused_and_the_vectors_stay(
    db_session: AsyncSession, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("specivo.services.local_embedder._DEFAULT_MODEL_DIR", tmp_path)
    onnx, tokenizer = _files(tmp_path, "eml-local")
    fingerprint = embedding_fingerprint.compute("local", "eml-local", DIMS)
    assert fingerprint == _expected_fingerprint(onnx, tokenizer)

    model = EmbeddingModel(
        name="eml-local",
        provider="local",
        model_name="eml-local",
        dimensions=DIMS,
        is_default=True,
        fingerprint=fingerprint,
    )
    db_session.add(model)
    await db_session.flush()
    await vectors.ensure_model_storage(db_session, model)
    _issue_id, chunk = await _issue(db_session, world, "Epsilon embedded")
    await vectors.upsert(db_session, model.id, chunk, _axis(3))
    assert embedding_fingerprint.files_state(model) is FilesState.OK

    onnx.write_bytes(b"onnx weights v2" * 64)

    assert embedding_fingerprint.files_state(model) is FilesState.CHANGED
    service = EmbeddingService()
    assert service.is_model_usable(model) is False
    # Refused before the ONNX file is opened (these bytes are no model): no vector, no error.
    assert service.embed_sync("a query", model, intent="query") is None
    assert await service.generate_embeddings(["a passage"], model) is None
    later, later_chunk = await _issue(db_session, world, "Zeta written after the change")
    assert await service.embed_pending(db_session, [("issue", later)]) == 0
    stored = await db_session.execute(
        text(f"SELECT embedding::text FROM chunk_embeddings WHERE model_id = {model.id} AND chunk_id = :c"),
        {"c": chunk},
    )
    assert stored.scalar_one() == "[" + ",".join("1" if i == 3 else "0" for i in range(DIMS)) + "]"
    assert await vectors.count_embeddings(db_session, model.id) == 1
    assert (
        later_chunk
        not in (await db_session.execute(text(f"SELECT chunk_id FROM chunk_embeddings WHERE model_id = {model.id}")))
        .scalars()
        .all()
    )


async def test_registration_fingerprints_the_files_and_defers_the_indexes(
    db_session: AsyncSession, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("specivo.services.local_embedder._DEFAULT_MODEL_DIR", tmp_path)
    await _model(db_session, "eml-current", default=True)
    reg = lifecycle.Registration(name="eml-next", model_name="eml-next-files", dimensions=DIMS)

    with pytest.raises(AppError) as missing:
        await lifecycle.register(db_session, reg, world.admin)
    assert missing.value.code == "embedding_model_files_missing"

    onnx, tokenizer = _files(tmp_path, "eml-next-files")
    model = await lifecycle.register(db_session, reg, world.admin)
    await vectors.ensure_model_storage(db_session, model, defer_index=True)

    assert (model.state, model.is_default, model.fingerprint) == (
        "building",
        False,
        _expected_fingerprint(onnx, tokenizer),
    )
    found = await db_session.execute(
        text("SELECT to_regclass(:p)::text, to_regclass(:i)::text"),
        {"p": vectors.CHUNKS.partition(model.id), "i": vectors.CHUNKS.index(model.id)},
    )
    assert found.one() == (f"chunk_embeddings_m{model.id}", None)
    [registered] = await _audit(db_session, AuditEvent.EMBEDDING_MODEL_REGISTERED, model.id)
    assert registered["fingerprint"] == model.fingerprint and "cli" not in registered

    refusals = {
        "embedding_model_name_taken": reg,
        "embedding_model_building_exists": lifecycle.Registration("eml-third", "eml-next-files", DIMS),
        "embedding_provider_unsupported": lifecycle.Registration("eml-hosted", "x", DIMS, provider="openai"),
        "embedding_model_too_large": lifecycle.Registration("eml-huge", "x", 5000),
    }
    for code, attempt in refusals.items():
        with pytest.raises(AppError) as refused:
            await lifecycle.register(db_session, attempt, None)
        assert refused.value.code == code


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


async def test_an_interrupted_backfill_of_a_building_model_resumes_to_one_vector_per_chunk(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _model(db_session, "eml-serving", default=True)
    building = EmbeddingModel(
        name="eml-filling", provider="mock", model_name="eml-filling", dimensions=DIMS, state="building"
    )
    db_session.add(building)
    await db_session.flush()
    await vectors.ensure_model_storage(db_session, building, defer_index=True)
    for i in range(12):
        await _issue(db_session, world, f"Backfill item {i}")
    await db_session.commit()

    real = EmbeddingService.generate_embeddings
    calls = {"n": 0}

    async def failing_second(self: Any, texts: list[str], model_: EmbeddingModel, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("encoder crashed")
        return await real(self, texts, model_, **kwargs)

    monkeypatch.setattr(EmbeddingService, "generate_embeddings", failing_second)
    with pytest.raises(RuntimeError):
        await EmbeddingService().backfill_model(db_session, building.id, batch_size=5)
    first = await vectors.count_embeddings(db_session, building.id)
    assert first == 5

    await EmbeddingService().backfill_model(db_session, building.id, batch_size=5)

    total = await db_session.scalar(select(func.count()).select_from(SearchChunk))
    assert await vectors.count_embeddings(db_session, building.id) == total
    assert await lifecycle.chunks_missing(db_session, building.id) == 0


# ---------------------------------------------------------------------------
# Rebuild, drop, grace period
# ---------------------------------------------------------------------------


async def test_rebuild_and_drop_refuse_what_they_must(
    db_session: AsyncSession, world: World, pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AppError) as active:
        await lifecycle.rebuild(db_session, pair.old.id, world.admin)
    assert active.value.code == "embedding_model_not_retired"
    with pytest.raises(AppError) as default:
        embedding_model_drop.refuse_active(pair.old)
    assert default.value.code == "embedding_model_is_default"

    retired = await _model(db_session, "eml-retired", state="retired")
    with pytest.raises(AppError) as busy:
        await lifecycle.rebuild(db_session, retired.id, world.admin)
    assert busy.value.code == "embedding_model_building_exists"
    with pytest.raises(AppError) as no_backfill:
        await lifecycle.refuse_backfill(db_session, retired)
    assert no_backfill.value.code == "embedding_model_retired"

    pair.new.state = "retired"
    await db_session.flush()
    with pytest.raises(AppError) as unknown_files:
        await lifecycle.rebuild(db_session, retired.id, world.admin)
    assert unknown_files.value.code == "embedding_model_unfingerprinted"
    retired.fingerprint = embedding_fingerprint.compute_for(retired)
    await db_session.flush()
    rebuilt = await lifecycle.rebuild(db_session, retired.id, world.admin)
    assert (rebuilt.state, rebuilt.retired_at) == ("building", None)
    # Its indexes are gone until a backfill has refreshed its document vectors and built them again.
    assert await vectors.model_indexes_valid(db_session, retired.id) == {
        "chunk_embeddings": False,
        "entity_vectors": False,
    }
    assert await _audit(db_session, AuditEvent.EMBEDDING_MODEL_REBUILT, retired.id) != []

    queued: list[int] = []
    monkeypatch.setattr(
        "specivo.tasks.vector_storage.drop_embedding_model.apply_async",
        lambda args, **_kw: queued.append(args[0]),
    )
    monkeypatch.setattr("specivo.services.embedding_model_runs.task_state", lambda _task_id: "PENDING")
    status = await embedding_model_drop.request_drop(db_session, rebuilt, world.admin)
    assert (status["running"], queued) == (True, [rebuilt.id])
    check = await lifecycle.check(db_session, rebuilt)
    assert "dropping" in check.problems


async def test_the_grace_period_decides_which_retired_models_are_dropped(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    old = await _model(db_session, "eml-old-retired", state="retired")
    young = await _model(db_session, "eml-young-retired", state="retired")
    kept = await _model(db_session, "eml-kept-retired", state="retired")
    old.retired_at, young.retired_at = now - timedelta(days=8), now - timedelta(days=6)
    await db_session.flush()

    due = {m.name for m in await lifecycle.drops_due(db_session, now)}
    assert {"eml-old-retired"} <= due
    assert not {young.name, kept.name} & due

    monkeypatch.setattr(lifecycle, "drop_after", lambda: None)
    assert await lifecycle.drops_due(db_session, now) == []


async def test_project_embedding_configs_is_gone(db_session: AsyncSession) -> None:
    import specivo.models as models

    assert await db_session.scalar(text("SELECT to_regclass('project_embedding_configs')")) is None
    assert not hasattr(models, "ProjectEmbeddingConfig")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_on_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command's engine and sessions are the test's own (rolled back)."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncSession]:
        yield db_session

    @asynccontextmanager
    async def engine() -> AsyncIterator[tuple[Any, Any]]:
        yield None, session

    monkeypatch.setattr("specivo.cli._job_engine.job_engine", engine)
    monkeypatch.setattr("specivo.services.link_suggestion_service.dispatch_compute", lambda **_kw: True)


@pytest.mark.usefixtures("cli_on_test_session")
async def test_the_command_line_lists_checks_refuses_and_activates(
    db_session: AsyncSession, world: World, pair: Pair
) -> None:
    from specivo.cli import embedding_models as cli

    lines: list[str] = []
    assert await cli.run(cli.build_parser().parse_args(["list"]), lines.append) == 0
    by_name = {line.split()[1]: line.split()[2:4] for line in lines}
    assert by_name["eml-old"] == ["active", "default"]
    assert by_name["eml-new"][0] == "building"

    await _issue(db_session, world, "Eta not embedded by the new model")
    lines.clear()
    assert await cli.run(cli.build_parser().parse_args(["activate", str(pair.new.id)]), lines.append) == 1
    assert lines[0].startswith("Refused (embedding_model_not_ready)")
    lines.clear()
    assert await cli.run(cli.build_parser().parse_args(["check", str(pair.new.id)]), lines.append) == 1
    assert '"chunks_missing"' in lines[0]

    await _fill_missing(db_session, pair.new)
    lines.clear()
    assert await cli.run(cli.build_parser().parse_args(["activate", str(pair.new.id)]), lines.append) == 0
    assert lines == ["Search now uses eml-new; eml-old retired."]
    [row] = await _audit(db_session, AuditEvent.EMBEDDING_MODEL_ACTIVATED, pair.new.id)
    assert row["cli"] is True


async def test_the_command_line_help_names_every_step(capsys: pytest.CaptureFixture[str]) -> None:
    from specivo.cli import embedding_models as cli

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    for step in ("list", "register", "backfill", "check", "activate", "rebuild", "drop"):
        assert step in out


# ---------------------------------------------------------------------------
# The whole replacement on committed data (concurrent index build and drop)
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_build_activate_and_drop_the_retired_model_on_committed_data() -> None:
    """Indexes built concurrently, activation, then the grace-period drop leaves the active model whole."""
    import os

    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["DATABASE_URL"])
    created: list[int] = []
    async with AsyncSession(engine) as session:
        defaults = list((await session.execute(select(EmbeddingModel.id).where(EmbeddingModel.is_default))).scalars())
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await session.execute(update(EmbeddingModel).values(is_default=False))
            old = EmbeddingModel(name="eml-c-old", provider="mock", model_name="eml-c-old", dimensions=DIMS)
            old.is_default = True
            new = EmbeddingModel(
                name="eml-c-new", provider="mock", model_name="eml-c-new", dimensions=DIMS, state="building"
            )
            session.add_all([old, new])
            await session.flush()
            created += [old.id, new.id]
            await vectors.ensure_model_storage(session, old)
            await vectors.ensure_model_storage(session, new, defer_index=True)
            await _fill_missing(session, new)
            await session.commit()
            assert (await lifecycle.check(session, new)).problems == ["index_missing"]

        await vectors.build_model_indexes(engine, new)

        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert all((await vectors.model_indexes_valid(session, new.id)).values())
            activated, previous = await lifecycle.activate(session, new.id, None)
            await session.commit()
            assert previous is not None and previous.id == old.id
            await session.execute(
                update(EmbeddingModel)
                .where(EmbeddingModel.id == old.id)
                .values(retired_at=datetime.now(UTC) - timedelta(days=30))
            )
            await session.commit()
            due = [m.id for m in await lifecycle.drops_due(session, datetime.now(UTC))]
            assert old.id in due and new.id not in due
            row = await session.get(EmbeddingModel, old.id)
            assert row is not None
            await embedding_model_drop.request(
                session, row, None, "eml-grace-1", reason=embedding_model_drop.REASON_GRACE_PERIOD
            )
            await session.commit()

        assert await embedding_model_drop.run(engine, old.id, "eml-grace-1") is True

        async with AsyncSession(engine) as session:
            assert await session.get(EmbeddingModel, old.id) is None
            current = await session.get(EmbeddingModel, new.id)
            assert current is not None and (current.state, current.is_default) == ("active", True)
            assert all((await vectors.model_indexes_valid(session, new.id)).values())
            [requested] = await _audit(session, AuditEvent.EMBEDDING_MODEL_DROP_REQUESTED, old.id)
            assert (requested["reason"], requested["autonomous"]) == ("grace_period", True)
    finally:
        async with AsyncSession(engine) as session:
            for model_id in created:
                await vectors.drop_model_storage(session, model_id)
                await session.execute(text("DELETE FROM maintenance_jobs WHERE scope = :s"), {"s": f"model:{model_id}"})
                await session.execute(text("DELETE FROM embedding_models WHERE id = :i"), {"i": model_id})
            await session.execute(update(EmbeddingModel).where(EmbeddingModel.id.in_(defaults)).values(is_default=True))
            await session.commit()
        await engine.dispose()


async def test_a_registration_whose_storage_fails_leaves_no_write_target(
    db_session: AsyncSession, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("specivo.services.local_embedder._DEFAULT_MODEL_DIR", tmp_path)
    current = await _model(db_session, "eml-stays", default=True)
    _files(tmp_path, "eml-busy-files")

    async def busy(_session: AsyncSession, _model: EmbeddingModel) -> None:
        raise vectors.VectorStorageBusyError("tables busy")

    monkeypatch.setattr(lifecycle, "create_storage", busy)
    reg = lifecycle.Registration(name="eml-busy", model_name="eml-busy-files", dimensions=DIMS)

    with pytest.raises(vectors.VectorStorageBusyError):
        await lifecycle.register_with_storage(db_session, reg, world.admin)

    assert await db_session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.name == "eml-busy")) is None
    assert [m.id for m in await write_targets(db_session)] == [current.id]


async def test_the_nightly_drop_goes_on_after_one_model_fails(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    from specivo.tasks import vector_storage

    first = await _model(db_session, "eml-night-a", state="retired")
    second = await _model(db_session, "eml-night-b", state="retired")
    first.retired_at = second.retired_at = datetime.now(UTC) - timedelta(days=30)
    await db_session.commit()

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncSession]:
        yield db_session

    asked: list[str] = []

    async def request_drop(_session: AsyncSession, model: EmbeddingModel, _actor: Any, **_kw: Any) -> dict:
        asked.append(model.name)
        if model.name == "eml-night-a":
            raise RuntimeError("queue down")
        return {}

    monkeypatch.setattr(vector_storage, "task_session", session)
    monkeypatch.setattr(embedding_model_drop, "request_drop", request_drop)

    await vector_storage._drop_retired_async()

    assert [name for name in asked if name.startswith("eml-night")] == ["eml-night-a", "eml-night-b"]
