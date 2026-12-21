"""The full link graph rebuild pages by id, skips unchanged sources, commits by batch and resumes.

The digest a rebuild compares (``entity_link_digest.current_digests``, read in
batches) must be the one ``rebuild_source`` stores, or every source would look
changed on every run: the first tests check that for each source type.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.models.attachment import Attachment
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.link_source_digest import LinkSourceDigest
from specivo.models.project import EnabledModule, Project
from specivo.models.wiki import WikiPage, WikiRedirect
from specivo.services import entity_link_digest as link_digest
from specivo.services import link_graph_admin_service as admin
from specivo.services import maintenance_jobs
from specivo.services.entity_link_digest import sources_to_rebuild
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, UserFactory
from tests.integration.link_graph_helpers import World, build_world, comment, grant, issue, page, rebuild

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "LRR")


@pytest.fixture(autouse=True)
def no_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every write of a test shares one transaction and so one ``now()``: no margin, or every link looks stale."""
    monkeypatch.setattr(link_digest, "STALE_MARGIN", timedelta(0))


def _factory(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")


async def _content(db: AsyncSession, world: World):
    """Five sources; ``guide`` and ``second`` hold an unresolved link, the other three do not."""
    guide = await page(db, world, world.home, "Guide", "See [[Setup]] and [[Missing Page]].")
    setup = await page(db, world, world.home, "Setup", "Plain text.")
    first = await issue(db, world, world.home, "First", "Read [[Guide]]")
    second = await issue(db, world, world.home, "Second", f"After {first.display_key} and {world.home.key}-999")
    note = await comment(db, world, first, f"Ping {second.display_key}")
    return guide, setup, first, second, note


@pytest.fixture
def rebuilt(monkeypatch) -> list[tuple[str, int]]:
    """Every source a rebuild touches, in order."""
    seen: list[tuple[str, int]] = []
    original = EntityLinkService.rebuild_source

    async def spy(self, session, source_type, source_id, **kwargs):
        seen.append((source_type, source_id))
        return await original(self, session, source_type, source_id, **kwargs)

    monkeypatch.setattr(EntityLinkService, "rebuild_source", spy)
    return seen


async def _job(db: AsyncSession, project_id: int) -> dict:
    row = await maintenance_jobs.describe(db, maintenance_jobs.JOB_LINK_REBUILD, f"project:{project_id}")
    assert row is not None
    return row


class TestDigests:
    async def test_a_rebuilt_source_is_unchanged_until_its_text_changes(self, db_session, world):
        guide, setup, first, second, note = await _content(db_session, world)
        await rebuild(db_session, guide, setup, first, second, note)

        assert await sources_to_rebuild(db_session, "issue", [first.id]) == []
        assert await sources_to_rebuild(db_session, "journal", [note.id]) == []
        assert await sources_to_rebuild(db_session, "wiki_page", [setup.id]) == []

        await db_session.execute(update(Issue).where(Issue.id == first.id).values(description="Now [[Setup]]"))
        await db_session.commit()
        assert await sources_to_rebuild(db_session, "issue", [first.id]) == [first.id]

    async def test_rebuild_replaces_digests_after_secret_rotation(self, db_session, world, monkeypatch):
        source = await issue(db_session, world, world.home, "Source", "Unchanged description.")
        await rebuild(db_session, source)
        assert await sources_to_rebuild(db_session, "issue", [source.id]) == []

        monkeypatch.setattr(link_digest.get_settings(), "secret_key", "rotated-link-source-test-key-sufficient-length")
        assert await sources_to_rebuild(db_session, "issue", [source.id]) == [source.id]

        await admin.run_full_rebuild(_factory(db_session), world.home.id, triggered_by="test")

        assert await sources_to_rebuild(db_session, "issue", [source.id]) == []

    async def test_a_source_with_an_unresolved_link_is_always_rebuilt(self, db_session, world):
        guide, setup, first, second, note = await _content(db_session, world)
        await rebuild(db_session, guide, setup, first, second, note)
        assert await sources_to_rebuild(db_session, "wiki_page", [guide.id, setup.id]) == [guide.id]
        assert await sources_to_rebuild(db_session, "issue", [first.id, second.id]) == [second.id]

    async def test_a_source_whose_target_changed_after_the_build_is_rebuilt(self, db_session, world):
        guide, setup, first, second, note = await _content(db_session, world)
        await rebuild(db_session, guide, setup, first, second, note)
        assert await sources_to_rebuild(db_session, "journal", [note.id]) == []

        # The linked issue changed (moved, renamed key) after the comment's links were built.
        later = datetime.now(UTC) + timedelta(hours=1)
        await db_session.execute(update(Issue).where(Issue.id == second.id).values(updated_at=later))
        await db_session.commit()
        assert await sources_to_rebuild(db_session, "journal", [note.id]) == [note.id]

        # A change to the project row (every rebuild stamps it at the end) leaves its sources alone.
        await db_session.execute(update(Project).where(Project.id == world.home.id).values(updated_at=later))
        await db_session.commit()
        assert await sources_to_rebuild(db_session, "issue", [first.id]) == []

        # The linked page went to the trash: the same text no longer links to it.
        assert await sources_to_rebuild(db_session, "issue", [first.id]) == []
        await WikiService().delete_page(db_session, guide.id, world.admin)
        await db_session.commit()
        assert await sources_to_rebuild(db_session, "issue", [first.id]) == [first.id]

    async def test_a_source_never_built_or_gone_is_rebuilt_and_its_digest_dropped(self, db_session, world):
        _guide, _setup, first, _second, _note = await _content(db_session, world)
        assert await sources_to_rebuild(db_session, "issue", [first.id, 987_654_321]) == [first.id, 987_654_321]

        await rebuild(db_session, first)
        assert await db_session.scalar(select(LinkSourceDigest.digest).where(LinkSourceDigest.source_id == first.id))
        await EntityLinkService().rebuild_sources(db_session, [("issue", 987_654_321)])
        stored = await db_session.scalar(
            select(LinkSourceDigest.source_id).where(LinkSourceDigest.source_id == 987_654_321)
        )
        assert stored is None


class TestResolutionChanges:
    """What the same text resolves to can change without the text: those sources are rebuilt."""

    async def test_a_key_no_project_had_resolves_once_the_project_exists(self, db_session, world):
        source = await issue(db_session, world, world.home, "Ahead", "Waits for LRRN-1 and [[LRRN:Plan]].")
        await rebuild(db_session, source)
        digest = await db_session.get(LinkSourceDigest, ("issue", source.id))
        assert digest is not None and digest.has_dropped_candidates
        assert await sources_to_rebuild(db_session, "issue", [source.id]) == [source.id]

        newp = ProjectFactory.build(key="LRRN", name="LRR New", is_public=False)
        db_session.add(newp)
        await db_session.flush()
        db_session.add_all(
            [EnabledModule(project_id=newp.id, name="wiki"), EnabledModule(project_id=newp.id, name="issue_tracking")]
        )
        await db_session.commit()
        target = await issue(db_session, world, newp, "First of the new project")
        plan = await page(db_session, world, newp, "Plan")

        await admin.run_full_rebuild(_factory(db_session), world.home.id, triggered_by="test")
        rows = (
            await db_session.execute(
                select(EntityLink.target_issue_id, EntityLink.target_wiki_page_id).where(
                    EntityLink.source_issue_id == source.id
                )
            )
        ).all()
        assert {r.target_issue_id for r in rows} - {None} == {target.id}
        assert {r.target_wiki_page_id for r in rows} - {None} == {plan.id}

    async def test_a_new_project_or_key_change_makes_built_sources_stale(self, db_session, world):
        guide, setup, first, second, note = await _content(db_session, world)
        await rebuild(db_session, guide, setup, first, second, note)
        assert await sources_to_rebuild(db_session, "journal", [note.id]) == []

        later = datetime.now(UTC) + timedelta(hours=1)
        await db_session.execute(update(Project).where(Project.id == world.hidden.id).values(created_at=later))
        await db_session.commit()
        assert await sources_to_rebuild(db_session, "journal", [note.id]) == [note.id]

    async def test_a_link_reached_through_a_redirect_is_always_rebuilt(self, db_session, world):
        old = await page(db_session, world, world.home, "Old Name")
        source = await page(db_session, world, world.home, "Pointer", "See [[Old Name]].")
        await rebuild(db_session, source)
        assert await sources_to_rebuild(db_session, "wiki_page", [source.id]) == []

        # Renamed: the link now reaches the page through the redirect, and a new page may take the old slug.
        await db_session.execute(update(WikiPage).where(WikiPage.id == old.id).values(slug="new-name"))
        db_session.add(WikiRedirect(wiki_id=old.wiki_id, title_from="old-name", redirected_to="new-name"))
        await db_session.commit()
        await rebuild(db_session, source)
        target = await db_session.scalar(
            select(EntityLink.target_wiki_page_id).where(EntityLink.source_wiki_page_id == source.id)
        )
        assert target == old.id
        assert await sources_to_rebuild(db_session, "wiki_page", [source.id]) == [source.id]

    async def test_a_newer_file_of_the_same_name_makes_the_source_stale(self, db_session, world):
        source = await issue(db_session, world, world.home, "With a file", "[notes](notes.txt)")
        db_session.add(_file(source.id, world, "lrr-notes-1"))
        await db_session.commit()
        await rebuild(db_session, source)
        assert await sources_to_rebuild(db_session, "issue", [source.id]) == []

        newer = _file(source.id, world, "lrr-notes-2")
        newer.created_at = datetime.now(UTC) + timedelta(hours=1)
        db_session.add(newer)
        await db_session.commit()
        assert await sources_to_rebuild(db_session, "issue", [source.id]) == [source.id]

    async def test_a_change_just_before_the_build_counts_within_the_margin(self, db_session, world, monkeypatch):
        guide, setup, first, second, note = await _content(db_session, world)
        await rebuild(db_session, guide, setup, first, second, note)
        # Stamped a minute before the build (its transaction began earlier) but committed after the build read it.
        await db_session.execute(
            update(Issue).where(Issue.id == second.id).values(updated_at=func.now() - timedelta(minutes=1))
        )
        await db_session.commit()
        assert await sources_to_rebuild(db_session, "journal", [note.id]) == []
        monkeypatch.setattr(link_digest, "STALE_MARGIN", timedelta(minutes=10))
        assert await sources_to_rebuild(db_session, "journal", [note.id]) == [note.id]


def _file(issue_id: int, world: World, disk_name: str) -> Attachment:
    return Attachment(
        container_type="Issue",
        container_id=issue_id,
        filename="notes.txt",
        disk_filename=disk_name,
        filesize=1,
        author_id=world.admin.id,
    )


class TestSkipUnchanged:
    async def test_a_second_rebuild_skips_what_did_not_change(self, db_session, world, rebuilt):
        guide, setup, first, second, note = await _content(db_session, world)
        factory = _factory(db_session)

        summary = await admin.run_full_rebuild(factory, world.home.id, triggered_by="test")
        assert (summary["sources"], summary["rebuilt"], summary["skipped"]) == (5, 5, 0)

        rebuilt.clear()
        summary = await admin.run_full_rebuild(factory, world.home.id, triggered_by="test")
        assert (summary["sources"], summary["rebuilt"], summary["skipped"]) == (5, 2, 3)
        assert set(rebuilt) == {("issue", second.id), ("wiki_page", guide.id)}
        assert (summary["edges"], summary["unresolved"], summary["status"]) == (6, 2, "success")

        # A text changed behind the graph's back (no queued rebuild ran): the next run picks it up.
        await db_session.execute(update(Issue).where(Issue.id == first.id).values(description="Now [[Setup]]"))
        await db_session.commit()
        rebuilt.clear()
        await admin.run_full_rebuild(factory, world.home.id, triggered_by="test")
        assert ("issue", first.id) in rebuilt
        target = await db_session.scalar(
            select(EntityLink.target_wiki_page_id).where(EntityLink.source_issue_id == first.id)
        )
        assert target == setup.id
        assert note.id

    async def test_force_rebuilds_every_source(self, db_session, world, rebuilt):
        await _content(db_session, world)
        factory = _factory(db_session)
        await admin.run_full_rebuild(factory, world.home.id)
        rebuilt.clear()

        summary = await admin.run_full_rebuild(factory, world.home.id, force=True)
        assert (summary["rebuilt"], summary["skipped"]) == (5, 0)
        assert len(rebuilt) == 5


class TestResume:
    async def test_a_failure_keeps_the_committed_batches_and_a_rerun_resumes(
        self, db_session, world, rebuilt, monkeypatch
    ):
        guide, setup, first, second, note = await _content(db_session, world)
        monkeypatch.setattr(admin, "LINK_SCAN_PAGE", 1)
        factory = _factory(db_session)
        reports: list[tuple[int, int]] = []

        async def failing(processed: int, total: int) -> None:
            reports.append((processed, total))
            if len(reports) == 2:
                raise RuntimeError("worker lost")

        with pytest.raises(RuntimeError, match="worker lost"):
            await admin.run_full_rebuild(factory, world.home.id, progress=failing)

        # Sources go issues first, then comments, then pages, each by id.
        assert rebuilt == [("issue", first.id), ("issue", second.id)]
        assert reports == [(1, 5), (2, 5)]
        job = await _job(db_session, world.home.id)
        assert (job["state"], job["processed"], job["cursor"]) == (
            "failed",
            2,
            {"phase": "issue", "last_id": second.id},
        )
        assert job["error"] == "RuntimeError" and job["resumable"]
        # The two committed batches stay rebuilt.
        assert await db_session.scalar(select(EntityLink.id).where(EntityLink.source_issue_id == first.id))

        rebuilt.clear()
        reports.clear()

        async def report(processed: int, total: int) -> None:
            reports.append((processed, total))

        summary = await admin.run_full_rebuild(factory, world.home.id, progress=report)
        assert rebuilt == [("journal", note.id), ("wiki_page", guide.id), ("wiki_page", setup.id)]
        assert reports == [(3, 5), (4, 5), (5, 5)]
        assert (summary["sources"], summary["rebuilt"], summary["resumed"], summary["status"]) == (
            5,
            5,
            True,
            "success",
        )
        job = await _job(db_session, world.home.id)
        assert (job["state"], job["processed"], job["attempts"], job["percent"]) == ("done", 5, 2, 100.0)

    async def test_restart_begins_again(self, db_session, world, rebuilt, monkeypatch):
        await _content(db_session, world)
        monkeypatch.setattr(admin, "LINK_SCAN_PAGE", 1)
        factory = _factory(db_session)

        async def failing(processed: int, _total: int) -> None:
            if processed == 3:
                raise RuntimeError("stop")

        with pytest.raises(RuntimeError):
            await admin.run_full_rebuild(factory, world.home.id, progress=failing)
        rebuilt.clear()

        summary = await admin.run_full_rebuild(factory, world.home.id, restart=True)
        assert summary["resumed"] is False and summary["sources"] == 5
        # Visited from the first source on: the issue and comment built before are unchanged and
        # skipped; the issue with an unresolved link and both pages (one unresolved, one never built) are rebuilt.
        assert (summary["skipped"], summary["rebuilt"]) == (2, 3)
        assert (await _job(db_session, world.home.id))["attempts"] == 1

    async def test_progress_runs_after_every_batch(self, db_session, world, monkeypatch):
        """Progress also refreshes the run lock: once per batch, not once per scanned page."""
        await _content(db_session, world)
        monkeypatch.setattr(admin, "LINK_REBUILD_BATCH", 1)
        reports: list[tuple[int, int]] = []

        async def report(processed: int, total: int) -> None:
            reports.append((processed, total))

        await admin.run_full_rebuild(_factory(db_session), world.home.id, progress=report)
        # Each type fits one scanned page; reported after each of the five one-source batches.
        assert [processed for processed, _total in reports] == [1, 2, 3, 4, 5]

    async def test_a_batch_failure_is_retried_alone(self, db_session, world, monkeypatch):
        _guide, _setup, first, _second, _note = await _content(db_session, world)
        original = EntityLinkService.rebuild_source
        attempts: list[int] = []

        async def flaky(self, session, source_type, source_id, **kwargs):
            if (source_type, source_id) == ("issue", first.id):
                attempts.append(1)
                if len(attempts) == 1:
                    raise RuntimeError("deadlock detected")
            return await original(self, session, source_type, source_id, **kwargs)

        monkeypatch.setattr(EntityLinkService, "rebuild_source", flaky)
        summary = await admin.run_full_rebuild(_factory(db_session), world.home.id)
        assert attempts == [1, 1]
        assert (summary["failed"], summary["rebuilt"], summary["status"]) == (0, 5, "success")

    async def test_resume_retries_a_failed_source_after_the_batch_commits(self, db_session, world, monkeypatch):
        _guide, _setup, first, _second, _note = await _content(db_session, world)
        original = EntityLinkService.rebuild_source
        attempts = 0

        async def flaky(self, session, source_type, source_id, **kwargs):
            nonlocal attempts
            if (source_type, source_id) == ("issue", first.id):
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("deadlock detected")
            return await original(self, session, source_type, source_id, **kwargs)

        async def interrupted(*args, **kwargs):
            raise RuntimeError("worker lost before retry")

        factory = _factory(db_session)
        monkeypatch.setattr(EntityLinkService, "rebuild_source", flaky)
        with monkeypatch.context() as patch:
            patch.setattr(admin, "_retry_alone", interrupted)
            with pytest.raises(RuntimeError, match="worker lost before retry"):
                await admin.run_full_rebuild(factory, world.home.id)

        summary = await admin.run_full_rebuild(factory, world.home.id)

        assert attempts == 2
        assert (summary["sources"], summary["failed"], summary["rebuilt"], summary["status"]) == (5, 0, 5, "success")

    async def test_a_source_that_keeps_failing_is_reported_without_the_message(self, db_session, world, monkeypatch):
        _guide, _setup, first, _second, _note = await _content(db_session, world)
        original = EntityLinkService.rebuild_source

        async def broken(self, session, source_type, source_id, **kwargs):
            if (source_type, source_id) == ("issue", first.id):
                raise RuntimeError("value 'hunter2-secret' violates a constraint")
            return await original(self, session, source_type, source_id, **kwargs)

        monkeypatch.setattr(EntityLinkService, "rebuild_source", broken)
        summary = await admin.run_full_rebuild(_factory(db_session), world.home.id)
        assert (summary["failed"], summary["status"]) == (1, "partial")
        assert summary["errors"] == [f"issue {first.id}: RuntimeError"]
        job = await _job(db_session, world.home.id)
        assert "hunter2" not in json.dumps(job) and "hunter2" not in json.dumps(summary)


async def test_the_status_payload_carries_the_job(admin_client, db_session, world):
    await _content(db_session, world)
    await admin.run_full_rebuild(_factory(db_session), None, triggered_by="test")
    resp = await admin_client.get("/api/v1/admin/links/rebuild/status/")
    assert resp.status_code == 200, resp.text
    job = resp.json()["job"]
    assert (job["job"], job["scope"], job["state"], job["total_is_estimate"]) == (
        "link_rebuild",
        "instance",
        "done",
        True,
    )
    assert job["processed"] >= 5


class TestFiguresByViewer:
    """A project manager sees the run's progress, not the figures that depend on links into other projects."""

    @pytest.fixture
    async def manager(self, db_session, world):
        user = UserFactory.build(login="lrr_manager", status="active")
        db_session.add(user)
        await db_session.commit()
        await grant(db_session, user, world.home, ["manage_project", "view_issues", "view_wiki"])
        return user

    async def _status(self, client, user, world) -> dict:
        resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
        assert resp.status_code == 200, resp.text
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        resp = await client.get(f"/api/v1/projects/{world.home.key}/links/rebuild/status/", headers=headers)
        assert resp.status_code == 200, resp.text
        stats = await client.get(f"/api/v1/projects/{world.home.key}/links/stats/", headers=headers)
        assert stats.status_code == 200, stats.text
        return {**resp.json(), "last_rebuild": stats.json()["last_rebuild"]}

    async def test_a_manager_sees_progress_but_not_rebuilt_or_skipped(self, client, db_session, world, manager):
        await _content(db_session, world)
        await admin.run_full_rebuild(_factory(db_session), world.home.id, triggered_by="test")

        payload = await self._status(client, manager, world)
        for result in (payload["last_result"], payload["last_rebuild"], payload["job"]["stats"]):
            assert not {"rebuilt", "skipped", "errors"} & set(result), result
        assert not {"cursor", "params", "task_id"} & set(payload["job"])
        assert payload["last_result"]["sources"] == 5 and payload["job"]["processed"] == 5

    async def test_a_global_admin_sees_every_figure(self, client, db_session, world):
        await _content(db_session, world)
        await admin.run_full_rebuild(_factory(db_session), world.home.id, triggered_by="test")

        payload = await self._status(client, world.admin, world)
        assert (payload["last_result"]["rebuilt"], payload["last_result"]["skipped"]) == (5, 0)
        assert payload["job"]["stats"]["rebuilt"] == 5 and payload["last_rebuild"]["rebuilt"] == 5
        assert {"cursor", "params", "task_id"} <= set(payload["job"])

    @pytest.mark.parametrize("as_admin", [False, True])
    async def test_the_search_reindex_job_shows_its_progress_only_to_a_manager(
        self, client, db_session, world, manager, as_admin
    ):
        from specivo.services.search_reindex_service import reindex_fts

        await _content(db_session, world)
        await reindex_fts(db_session, project_id=world.home.id, task_id="lrr-fts")
        user = world.admin if as_admin else manager
        resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
        headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
        for url in (
            f"/api/v1/projects/{world.home.key}/search/reindex/status/",
            f"/api/v1/projects/{world.home.key}/search/fts/",
        ):
            resp = await client.get(url, headers=headers)
            assert resp.status_code == 200, resp.text
            job = resp.json()["job"]
            assert (job["state"], job["resumable"]) == ("done", False) and job["processed"] >= 1
            hidden = {"cursor", "params", "task_id"} & set(job)
            assert hidden == ({"cursor", "params", "task_id"} if as_admin else set())
