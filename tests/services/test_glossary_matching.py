"""Stored glossary mentions: rule rows from issues and pages, precedence over the model, rejected and archived
concepts, idempotency, departed sources, the rematch run and its lock, and the hooks that queue it.

No AI provider is configured and no model client can be built: every test runs the matcher alone.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.locks import beat_lock
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention, EntityConcept
from specivo.models.issue import Issue
from specivo.schemas.glossary import AliasIn, GlossaryConceptCreate, GlossaryConceptUpdate
from specivo.services import acting_principal, glossary_matching, glossary_rematch
from specivo.services.ai_provider_service import AiProviderService
from specivo.services.entity_link_index import _PENDING_KEY as LINKS_PENDING
from specivo.services.glossary_matching import match_items, match_sources
from specivo.services.glossary_rematch import rematch_project, run_lock_key, run_rematch
from specivo.services.glossary_service import GlossaryService
from specivo.services.glossary_text import issue_text, page_text
from specivo.services.llm_client import OpenAICompatibleClient
from specivo.tasks import entity_links as link_tasks
from specivo.tasks import glossary as glossary_tasks
from tests.integration.link_graph_helpers import World, build_world, issue, page

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_glossary = GlossaryService()


@pytest.fixture(autouse=True)
def _no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any attempt to build a model client or send an HTTP request."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("the glossary matcher must not reach a model")

    monkeypatch.setattr(OpenAICompatibleClient, "__init__", refuse)
    monkeypatch.setattr(AiProviderService, "client_for", staticmethod(refuse))
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "GMS")


@pytest.fixture
def on_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the tasks on the test's session."""

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(glossary_tasks, "task_session", session)
    monkeypatch.setattr("specivo.tasks._async.task_session", session)


async def _curate(
    db: AsyncSession, world: World, name: str, aliases: list[str | AliasIn] | None = None
) -> EntityConcept:
    with acting_principal.signed_in(world.admin.id):
        created = await _glossary.create(
            db, world.home, GlossaryConceptCreate(name=name, aliases=aliases or []), world.admin
        )
    await db.commit()
    return created


async def _update(db: AsyncSession, world: World, concept: EntityConcept, **fields: object) -> None:
    with acting_principal.signed_in(world.admin.id):
        await _glossary.update(db, world.home, concept, GlossaryConceptUpdate(**fields), world.admin)
    await db.commit()


async def _rows(db: AsyncSession, concept_id: int | None = None) -> list[ConceptMention]:
    stmt = select(ConceptMention).order_by(ConceptMention.id).execution_options(populate_existing=True)
    if concept_id is not None:
        stmt = stmt.where(ConceptMention.concept_id == concept_id)
    return list((await db.execute(stmt)).scalars())


async def _match(db: AsyncSession, *items: tuple[str, int]) -> glossary_matching.MatchSummary:
    summary = await match_items(db, list(items))
    await db.commit()
    return summary


async def test_an_issue_that_mentions_a_term_gets_a_rule_mention_with_its_exact_span(db_session, world):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    staff = await issue(db_session, world, world.home, "Staff login", "We should enable sso for staff.")
    crossover = await issue(db_session, world, world.home, "Crossover", "Keep the SSOT document current.")

    await _match(db_session, ("issue", staff.id), ("issue", crossover.id))

    rows = await _rows(db_session, sso.id)
    assert [r.source_issue_id for r in rows] == [staff.id]
    row = rows[0]
    text = issue_text(staff.subject, staff.description)
    assert text[row.span_start : row.span_end] == "sso"
    assert row.passage == text[max(0, row.span_start - 80) : row.span_end + 80]
    assert (row.origin, row.origin_detail, row.confidence, row.match_count) == ("rule", "glossary", 1.0, 1)
    assert row.rejected_at is None and row.confirmed_at is None


async def test_a_page_title_and_text_count_and_the_span_is_in_the_page_text(db_session, world):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    body = "Plan: roll out single sign-on (SSO), then `sso`."
    design = await page(db_session, world, world.home, "SSO rollout", body)

    await _match(db_session, ("wiki_page", design.id))

    [row] = await _rows(db_session, sso.id)
    text = page_text("SSO rollout", body)
    assert row.source_wiki_page_id == design.id
    assert (row.span_start, row.span_end) == (0, 3) and text[0:3] == "SSO"
    assert row.match_count == 3  # the title, the name and the alias; not the code span
    assert row.passage == text[: 3 + 80]


async def test_a_rule_match_takes_over_the_models_row_and_keeps_its_id(db_session, world):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    bug = await issue(db_session, world, world.home, "Login", "The SSO page times out.")
    model_row = ConceptMention(
        concept_id=sso.id,
        source_issue_id=bug.id,
        passage="SSO page",
        span_start=0,
        span_end=8,
        confidence=0.55,
        origin="llm",
        origin_detail="small-model",
    )
    db_session.add(model_row)
    await db_session.commit()

    summary = await _match(db_session, ("issue", bug.id))

    [row] = await _rows(db_session, sso.id)
    assert row.id == model_row.id and summary.updated == 1 and summary.inserted == 0
    assert (row.origin, row.origin_detail, row.confidence) == ("rule", "glossary", 1.0)
    text = issue_text(bug.subject, bug.description)
    assert text[row.span_start : row.span_end] == "SSO"


async def test_a_rejected_mention_stays_rejected_and_is_not_recreated(db_session, world):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    bug = await issue(db_session, world, world.home, "Login", "The SSO page times out.")
    await _match(db_session, ("issue", bug.id))
    [row] = await _rows(db_session, sso.id)
    row.rejected_at = utcnow()
    await db_session.commit()
    before = (row.id, row.passage, row.span_start, row.match_count)

    bug.description = "SSO, SSO and single sign-on everywhere."
    await db_session.commit()
    await _match(db_session, ("issue", bug.id))

    [again] = await _rows(db_session, sso.id)
    assert (again.id, again.passage, again.span_start, again.match_count) == before
    assert again.rejected_at is not None


async def test_a_rejection_made_after_the_read_is_never_undone(db_session, world):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    kept = await issue(db_session, world, world.home, "SSO here", "SSO")
    gone = await issue(db_session, world, world.home, "SSO there")
    await _match(db_session, ("issue", kept.id), ("issue", gone.id))
    rows = {r.source_issue_id: r for r in await _rows(db_session, sso.id)}
    gone.subject = "Nothing now"
    kept.description = "SSO and SSO"
    await db_session.commit()

    # The writer read the rows; a person rejects both before it writes.
    existing = await glossary_matching._project_mentions(
        db_session, world.home.id, [("issue", kept.id), ("issue", gone.id)]
    )
    compiled = await glossary_matching.compiled_terms(db_session, world.home.id)
    hits = {("issue", kept.id): glossary_matching.hits_by_concept(issue_text(kept.subject, kept.description), compiled)}
    changes, stale = glossary_matching._reconcile(existing, hits, glossary_matching._rule_columns())
    assert [c[0] for c in changes] == [rows[kept.id].id] and stale == [rows[gone.id].id]
    await db_session.execute(
        update(ConceptMention).where(ConceptMention.concept_id == sso.id).values(rejected_at=utcnow())
    )
    assert await glossary_matching._update_rows(db_session, changes) == 0
    assert await glossary_matching._delete_rows(db_session, stale) == 0
    await db_session.commit()

    after = {r.source_issue_id: r for r in await _rows(db_session, sso.id)}
    assert set(after) == {kept.id, gone.id} and all(r.rejected_at is not None for r in after.values())
    assert after[kept.id].match_count == 2  # "SSO here" and "SSO": unchanged


async def test_a_description_edit_queues_no_rematch(db_session, world, _no_glossary_rematch_queue):
    sso = await _curate(db_session, world, "Single sign-on")
    _no_glossary_rematch_queue.reset_mock()
    before = await glossary_matching.terms_fingerprint(db_session, world.home.id)
    await _update(db_session, world, sso, description="Signing in once.", kind="feature")
    assert _no_glossary_rematch_queue.call_count == 0
    assert await glossary_matching.terms_fingerprint(db_session, world.home.id) == before
    await _update(db_session, world, sso, aliases=[AliasIn(term="SSO", match_case=True)])
    assert _no_glossary_rematch_queue.call_count == 1
    assert await glossary_matching.terms_fingerprint(db_session, world.home.id) != before


async def test_matching_twice_changes_nothing(db_session, world):
    await _curate(db_session, world, "Single sign-on", ["SSO", AliasIn(term="CI", match_case=True)])
    first = await issue(db_session, world, world.home, "CI and SSO", "Single sign-on for the CI pipeline.")
    second = await page(db_session, world, world.home, "Notes", "SSO notes")
    items = [("issue", first.id), ("wiki_page", second.id)]

    await _match(db_session, *items)
    snapshot = [(r.id, r.passage, r.span_start, r.span_end, r.match_count) for r in await _rows(db_session)]
    again = await _match(db_session, *items)

    assert [(r.id, r.passage, r.span_start, r.span_end, r.match_count) for r in await _rows(db_session)] == snapshot
    assert (again.inserted, again.updated, again.deleted) == (0, 0, 0)
    assert snapshot[0][4] == 4  # CI twice, SSO and the name


async def test_an_alias_added_links_and_removed_unlinks_exactly_its_sources_and_archive_removes_all(
    db_session, world, _no_glossary_rematch_queue
):
    sso = await _curate(db_session, world, "Single sign-on")
    by_name = await issue(db_session, world, world.home, "Single sign-on rollout")
    by_alias = await issue(db_session, world, world.home, "OIDC login fails")
    other = await _curate(db_session, world, "Ledger")
    ledger = await issue(db_session, world, world.home, "Ledger totals")
    await rematch_project(db_session, world.home.id)
    assert {r.source_issue_id for r in await _rows(db_session, sso.id)} == {by_name.id}

    await _update(db_session, world, sso, add_aliases=["OIDC login"])
    assert any(c.kwargs["args"] == [world.home.id] for c in _no_glossary_rematch_queue.call_args_list)
    await rematch_project(db_session, world.home.id)
    assert {r.source_issue_id for r in await _rows(db_session, sso.id)} == {by_name.id, by_alias.id}

    await _update(db_session, world, sso, remove_aliases=["oidc login"])
    await rematch_project(db_session, world.home.id)
    assert {r.source_issue_id for r in await _rows(db_session, sso.id)} == {by_name.id}
    assert {r.source_issue_id for r in await _rows(db_session, other.id)} == {ledger.id}

    with acting_principal.signed_in(world.admin.id):
        await _glossary.archive(db_session, world.home, sso, world.admin)
    await db_session.commit()
    await rematch_project(db_session, world.home.id)
    assert await _rows(db_session, sso.id) == []
    assert {r.source_issue_id for r in await _rows(db_session, other.id)} == {ledger.id}


async def test_a_source_moved_to_another_project_loses_its_rule_mentions(db_session, world):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    bug = await issue(db_session, world, world.home, "SSO bug")
    await _match(db_session, ("issue", bug.id))
    assert len(await _rows(db_session, sso.id)) == 1

    moved = await db_session.get(Issue, bug.id)
    assert moved is not None
    moved.project_id, moved.project_key = world.hidden.id, world.hidden.key
    await db_session.commit()
    summary = await _match(db_session, ("issue", bug.id))

    assert await _rows(db_session, sso.id) == [] and summary.deleted == 1


async def test_a_subject_change_queues_the_link_rebuild_that_runs_the_matcher(db_session, world, on_test_session):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    bug = await issue(db_session, world, world.home, "Login fails")
    db_session.sync_session.info.pop(LINKS_PENDING, None)

    bug.subject = "SSO login fails"
    await db_session.flush()
    assert ("issue", bug.id) in db_session.sync_session.info[LINKS_PENDING]
    await db_session.commit()

    assert await link_tasks._rebuild_async([("issue", bug.id)]) == []
    [row] = await _rows(db_session, sso.id)
    assert row.source_issue_id == bug.id and (row.span_start, row.span_end) == (0, 3)


async def test_a_glossary_write_queues_a_rematch_only_when_it_commits(db_session, world, _no_glossary_rematch_queue):
    sso = await _curate(db_session, world, "Single sign-on")
    assert [c.kwargs["args"] for c in _no_glossary_rematch_queue.call_args_list] == [[world.home.id]]
    _no_glossary_rematch_queue.reset_mock()

    with acting_principal.signed_in(world.admin.id):
        await _glossary.update(db_session, world.home, sso, GlossaryConceptUpdate(add_aliases=["SSO"]), world.admin)
    await db_session.rollback()
    assert _no_glossary_rematch_queue.call_count == 0


async def test_a_run_finds_the_lock_taken_does_nothing_and_the_holder_runs_again(
    db_session, world, on_test_session, monkeypatch, _no_glossary_rematch_queue
):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    await issue(db_session, world, world.home, "SSO bug")
    _no_glossary_rematch_queue.reset_mock()

    async with beat_lock(run_lock_key(world.home.id), 60) as acquired:
        assert acquired
        assert await glossary_tasks._rematch_async(world.home.id) == {"status": "busy"}
    assert await _rows(db_session, sso.id) == []

    # A change queued while a run holds the lock: the request finds it busy, and the run queues one more.
    real = glossary_rematch.rematch_project
    busy: list[dict] = []

    async def with_a_request_meanwhile(session, project_id, batch_size=glossary_matching.BATCH_SIZE):
        busy.append(await glossary_tasks._rematch_async(project_id))
        return await real(session, project_id, batch_size)

    monkeypatch.setattr(glossary_rematch, "rematch_project", with_a_request_meanwhile)
    result = await run_rematch(db_session, world.home.id)
    assert busy == [{"status": "busy"}]
    assert result["status"] == "done" and result["inserted"] == 1
    assert [c.kwargs["args"] for c in _no_glossary_rematch_queue.call_args_list] == [[world.home.id]]
    assert world.home.id not in await glossary_rematch.stale_project_ids(db_session)

    # A run with no request meanwhile queues nothing more.
    monkeypatch.setattr(glossary_rematch, "rematch_project", real)
    _no_glossary_rematch_queue.reset_mock()
    again = await run_rematch(db_session, world.home.id)
    assert again["inserted"] == 0 and _no_glossary_rematch_queue.call_count == 0


async def test_a_run_that_fails_in_a_batch_completes_when_run_again(db_session, world, monkeypatch):
    sso = await _curate(db_session, world, "Single sign-on", ["SSO"])
    bugs = [(await issue(db_session, world, world.home, f"SSO bug {n}")).id for n in range(3)]
    sso_id = sso.id
    calls = {"n": 0}

    async def flaky(session, project_id, items):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("database went away")
        return await match_sources(session, project_id, items)

    monkeypatch.setattr(glossary_rematch, "match_sources", flaky)
    project_id = world.home.id
    with pytest.raises(RuntimeError):
        await rematch_project(db_session, project_id, batch_size=1)
    await db_session.rollback()
    assert {r.source_issue_id for r in await _rows(db_session, sso_id)} == {bugs[0]}

    monkeypatch.setattr(glossary_rematch, "match_sources", match_sources)
    await rematch_project(db_session, project_id, batch_size=1)
    assert {r.source_issue_id for r in await _rows(db_session, sso_id)} == set(bugs)


async def test_the_backfill_queues_projects_whose_glossary_changed(db_session, world, on_test_session):
    from specivo.core.redis import get_redis

    await _curate(db_session, world, "Single sign-on")
    await (await get_redis()).delete(glossary_rematch.matched_key(world.home.id))
    assert world.home.id in await glossary_rematch.stale_project_ids(db_session)
    await run_rematch(db_session, world.home.id)
    assert world.home.id not in await glossary_rematch.stale_project_ids(db_session)
    assert world.home.id not in await glossary_tasks._backfill_async()


async def test_rematch_inserts_more_mentions_than_fit_in_one_statement(db_session, world):
    concepts = [await _curate(db_session, world, f"Component {n}") for n in range(30)]
    description = ", ".join(concept.name for concept in concepts)
    sources = [await issue(db_session, world, world.home, f"Inventory {n}", description) for n in range(100)]

    summary = await match_sources(db_session, world.home.id, [("issue", source.id) for source in reversed(sources)])
    await db_session.commit()

    assert summary.inserted == 3000
    assert [row.source_issue_id for row in await _rows(db_session)] == [
        source.id for source in sources for _ in concepts
    ]


async def test_stale_mention_delete_accepts_more_ids_than_fit_in_one_statement(db_session, world):
    concept = await _curate(db_session, world, "Component")
    stale = await issue(db_session, world, world.home, "Component inventory")
    kept = await issue(db_session, world, world.home, "Component report")
    await match_sources(db_session, world.home.id, [("issue", stale.id), ("issue", kept.id)])
    rows = {row.source_issue_id: row for row in await _rows(db_session, concept.id)}
    stale_id, kept_id = rows[stale.id].id, rows[kept.id].id
    rows[kept.id].rejected_at = utcnow()
    await db_session.flush()

    ids = [stale_id, kept_id, *range(-33_000, 0)]
    assert await glossary_matching._delete_rows(db_session, ids) == 1
    assert [row.id for row in await _rows(db_session, concept.id)] == [kept_id]
