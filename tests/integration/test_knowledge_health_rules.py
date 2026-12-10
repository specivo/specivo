"""The knowledge health rules on the database: each rule's finding, what clears it, and what never makes one.

Every time is set explicitly and the report runs at ``NOW`` (2026-12-01 12:00 UTC).
Readers are non-admin members unless a test says otherwise; an admin would see everything.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.journal import Journal
from specivo.models.wiki import WikiPage
from specivo.services import decision_relations, knowledge_health
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.knowledge_health_report import Report, dismiss, report
from specivo.services.wiki_service import WikiService
from tests.factories.decision import add_decision
from tests.integration.knowledge_health_world import (
    NOW,
    World,
    add_issue,
    add_page,
    at,
    build_world,
    change_issue,
    days_before,
    edit_page,
    finish,
    link,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "KHR")


async def _report(db: AsyncSession, world: World, who: str = "editor", *rules: str, **kw: object) -> Report:
    return await report(db, world.user(who), world.project, rules=list(rules) or None, limit=200, now=NOW, **kw)  # type: ignore[arg-type]


def _refs(result: Report, rule: str) -> list[str]:
    return [r.finding.subject_ref for r in result.items if r.finding.rule == rule]


async def _documented_page(db: AsyncSession, world: World, *, edited: str = "2026-11-10") -> tuple[WikiPage, object]:
    issue = await add_issue(db, world, "Payment retries", created=at("2026-11-01"))
    page = await add_page(db, world, "Payment design", edited=at(edited))
    await link(db, world, page, issue, "documents")
    return page, issue


# -- stale_page ----------------------------------------------------------------------------------


async def test_closing_a_documented_issue_makes_the_page_stale_and_editing_clears_it(
    db_session: AsyncSession, world: World
) -> None:
    page, issue = await _documented_page(db_session, world)
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []

    await finish(db_session, world, issue, when=at("2026-11-20T09:00:00"))
    result = await _report(db_session, world, "editor", "stale_page")
    [found] = result.items
    assert found.finding.subject_ref == world.page_ref(page)
    assert found.finding.title == "Payment design"
    assert found.finding.reason == (
        f"{world.ref(issue)} was closed on 2026-11-20, after the page was last edited on 2026-11-10"
    )
    assert found.finding.facts["issues"] == [
        {"issue_id": issue.id, "ref": world.ref(issue), "change": "closed", "changed_at": "2026-11-20T09:00:00+00:00"}
    ]
    assert found.finding.detected_at == at("2026-11-20T09:00:00")
    assert result.totals["stale_page"] == 1

    await edit_page(db_session, world, page, "Retries are in.", edited=at("2026-11-22"))
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []


async def test_an_assignee_change_does_not_make_the_page_stale(db_session: AsyncSession, world: World) -> None:
    _page, issue = await _documented_page(db_session, world)
    await change_issue(db_session, world, issue, when=at("2026-11-20"), assigned_to_id=world.user("editor").id)
    await change_issue(db_session, world, issue, when=at("2026-11-21"), done_ratio=50)
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []


async def test_subject_description_and_reopen_count_a_resolve_too(db_session: AsyncSession, world: World) -> None:
    page, issue = await _documented_page(db_session, world)
    await change_issue(db_session, world, issue, when=at("2026-11-12"), subject="Payment retries with backoff")
    [found] = (await _report(db_session, world, "editor", "stale_page")).items
    assert found.finding.facts["issues"][0]["change"] == "subject"
    assert found.finding.reason.startswith(f"The subject of {world.ref(issue)} changed on 2026-11-12")

    await change_issue(db_session, world, issue, when=at("2026-11-14"), description="Retry three times.")
    await finish(db_session, world, issue, when=at("2026-11-15"), status="resolved")
    [found] = (await _report(db_session, world, "editor", "stale_page")).items
    assert found.finding.facts["issues"][0]["change"] == "resolved"

    # Resolved -> Closed is not a change of finished-ness; a reopen is.
    await finish(db_session, world, issue, when=at("2026-11-16"), status="closed")
    [found] = (await _report(db_session, world, "editor", "stale_page")).items
    assert found.finding.facts["issues"][0]["change"] == "resolved"
    await change_issue(db_session, world, issue, when=at("2026-11-18"), status_id=world.statuses["new"].id)
    [found] = (await _report(db_session, world, "editor", "stale_page")).items
    assert found.finding.facts["issues"][0]["change"] == "reopened"
    assert page.id == found.finding.subject_id


async def test_closed_before_the_edit_then_reopened_after_it(db_session: AsyncSession, world: World) -> None:
    _page, issue = await _documented_page(db_session, world)
    await finish(db_session, world, issue, when=at("2026-11-05"))
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []
    await change_issue(db_session, world, issue, when=at("2026-11-25"), status_id=world.statuses["new"].id)
    [found] = (await _report(db_session, world, "editor", "stale_page")).items
    assert found.finding.reason.startswith(f"{world.ref(issue)} was reopened on 2026-11-25")


async def test_a_typed_link_either_way_round_counts_and_see_also_does_not(
    db_session: AsyncSession, world: World
) -> None:
    implemented = await add_issue(db_session, world, "Ledger export")
    implements_page = await add_page(db_session, world, "Ledger", edited=at("2026-11-10"))
    await link(db_session, world, implemented, implements_page, "implements")
    related = await add_issue(db_session, world, "Ledger colours")
    related_page = await add_page(db_session, world, "Colours", edited=at("2026-11-10"))
    await link(db_session, world, related_page, related, "see_also")
    for issue in (implemented, related):
        await finish(db_session, world, issue, when=at("2026-11-20"))
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == [
        world.page_ref(implements_page)
    ]


async def test_grace_period_boundary_and_settings_override(db_session: AsyncSession, world: World) -> None:
    page, issue = await _documented_page(db_session, world, edited="2026-11-10T08:00:00")
    await finish(db_session, world, issue, when=at("2026-11-11T07:59:59"))
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []

    # Exactly at the end of the grace day is still inside it; one second later is not.
    await change_issue(db_session, world, issue, when=at("2026-11-11T08:00:00"), subject="Retries v2")
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []
    await change_issue(db_session, world, issue, when=at("2026-11-11T08:00:01"), subject="Retries v3")
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == [world.page_ref(page)]

    world.project.settings = {"knowledge_health": {"stale_page": {"grace_days": 3}}}
    await db_session.flush()
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []


async def test_last_edit_is_the_latest_version_not_the_page_row(db_session: AsyncSession, world: World) -> None:
    page, issue = await _documented_page(db_session, world)
    await finish(db_session, world, issue, when=at("2026-11-20"))
    # A metadata-only change (protected) after the issue's change moves wiki_pages.updated_at, not the content.
    await WikiService().set_protected(db_session, page, True, world.user("admin"))
    await db_session.execute(update(WikiPage).where(WikiPage.id == page.id).values(updated_at=at("2026-11-28")))
    await db_session.flush()
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == [world.page_ref(page)]


async def test_one_finding_per_page_naming_every_changed_issue(db_session: AsyncSession, world: World) -> None:
    page, first = await _documented_page(db_session, world)
    second = await add_issue(db_session, world, "Refund flow")
    await link(db_session, world, page, second, "implements")
    await finish(db_session, world, first, when=at("2026-11-20"))
    await finish(db_session, world, second, when=at("2026-11-25"))
    [found] = (await _report(db_session, world, "editor", "stale_page")).items
    assert [i["ref"] for i in found.finding.facts["issues"]] == [world.ref(second), world.ref(first)]
    assert found.finding.reason.endswith("(1 more issue changed)")


async def test_a_page_in_the_trash_is_never_stale(db_session: AsyncSession, world: World) -> None:
    page, issue = await _documented_page(db_session, world)
    await finish(db_session, world, issue, when=at("2026-11-20"))
    page.deleted_at = at("2026-11-21")
    await db_session.flush()
    assert _refs(await _report(db_session, world, "editor", "stale_page"), "stale_page") == []


# -- resolved_without_docs -----------------------------------------------------------------------


async def test_a_finished_feature_without_docs_is_reported_and_a_bug_is_not(
    db_session: AsyncSession, world: World
) -> None:
    feature = await add_issue(db_session, world, "Export to CSV", created=days_before(40))
    bug = await add_issue(db_session, world, "Crash on export", tracker="bug", created=days_before(40))
    for issue in (feature, bug):
        await finish(db_session, world, issue, when=days_before(10))
    result = await _report(db_session, world, "editor", "resolved_without_docs")
    [found] = result.items
    assert found.finding.subject_ref == world.ref(feature)
    assert found.finding.reason == (
        f"{world.ref(feature)} was finished on 2026-11-21 and no wiki page documents or mentions it"
    )
    assert found.finding.facts == {"finished_at": "2026-11-21T12:00:00+00:00"}

    world.project.settings = {"knowledge_health": {"resolved_without_docs": {"trackers": ["bug"]}}}
    await db_session.flush()
    result = await _report(db_session, world, "editor", "resolved_without_docs")
    assert _refs(result, "resolved_without_docs") == [world.ref(bug)]


async def test_a_documents_link_or_a_mention_clears_it(db_session: AsyncSession, world: World) -> None:
    linked = await add_issue(db_session, world, "Export to CSV", created=days_before(40))
    mentioned = await add_issue(db_session, world, "Export to PDF", created=days_before(40))
    reverse = await add_issue(db_session, world, "Export to XML", created=days_before(40))
    for issue in (linked, mentioned, reverse):
        await finish(db_session, world, issue, when=days_before(10))
    assert len((await _report(db_session, world, "editor", "resolved_without_docs")).items) == 3

    docs = await add_page(db_session, world, "Exports", edited=days_before(5))
    await link(db_session, world, docs, linked, "documents")
    await add_page(db_session, world, "Formats", f"PDF came with {world.ref(mentioned)}.", edited=days_before(5))
    other_docs = await add_page(db_session, world, "XML", edited=days_before(5))
    await link(db_session, world, reverse, other_docs, "implements")
    assert (await _report(db_session, world, "editor", "resolved_without_docs")).items == []


async def test_window_reopen_and_a_mention_from_the_trash(db_session: AsyncSession, world: World) -> None:
    old = await add_issue(db_session, world, "Old export", created=days_before(200))
    await finish(db_session, world, old, when=days_before(91))
    reopened = await add_issue(db_session, world, "Reopened export", created=days_before(40))
    await finish(db_session, world, reopened, when=days_before(20))
    await change_issue(db_session, world, reopened, when=days_before(15), status_id=world.statuses["new"].id)
    trashed = await add_issue(db_session, world, "Trashed docs", created=days_before(40))
    await finish(db_session, world, trashed, when=days_before(10))
    page = await add_page(db_session, world, "Old notes", f"See {world.ref(trashed)}.", edited=days_before(5))
    page.deleted_at = days_before(1)
    await db_session.flush()
    assert _refs(await _report(db_session, world, "editor", "resolved_without_docs"), "resolved_without_docs") == [
        world.ref(trashed)
    ]

    world.project.settings = {"knowledge_health": {"resolved_without_docs": {"closed_within_days": 120}}}
    await db_session.flush()
    refs = _refs(await _report(db_session, world, "editor", "resolved_without_docs"), "resolved_without_docs")
    assert refs == [world.ref(trashed), world.ref(old)]


async def test_finished_at_window_boundary(db_session: AsyncSession, world: World) -> None:
    inside = await add_issue(db_session, world, "Inside", created=days_before(100))
    outside = await add_issue(db_session, world, "Outside", created=days_before(100))
    await finish(db_session, world, inside, when=NOW - timedelta(days=90) + timedelta(seconds=1))
    await finish(db_session, world, outside, when=NOW - timedelta(days=90) - timedelta(seconds=1))
    refs = _refs(await _report(db_session, world, "editor", "resolved_without_docs"), "resolved_without_docs")
    assert refs == [world.ref(inside)]


# -- decision_without_issue ----------------------------------------------------------------------


async def test_an_accepted_decision_without_an_implementing_issue(db_session: AsyncSession, world: World) -> None:
    author = world.user("manager")
    old = await add_decision(
        db_session, project=world.project, author=author, title="Use queues", decided_on=days_before(20).date()
    )
    await add_decision(
        db_session, project=world.project, author=author, title="Young", decided_on=days_before(10).date()
    )
    await add_decision(
        db_session,
        project=world.project,
        author=author,
        title="Nothing to do",
        decided_on=days_before(30).date(),
        needs_implementation=False,
    )
    await add_decision(
        db_session,
        project=world.project,
        author=author,
        title="Maybe",
        status="proposed",
        decided_on=days_before(30).date(),
    )
    implemented = await add_decision(
        db_session, project=world.project, author=author, title="Done", decided_on=days_before(30).date()
    )
    issue = await add_issue(db_session, world, "Carry it out")
    await decision_relations.link(
        db_session, world.project, implemented, "implemented_by", world.ref(issue), world.user("admin")
    )
    result = await _report(db_session, world, "viewer", "decision_without_issue")
    [found] = result.items
    assert found.finding.subject_ref == f"decision:{world.prefix}/{old.number}"
    assert found.finding.reason == "Accepted on 2026-11-11 and still needs implementation, but no issue implements it"

    world.project.settings = {"knowledge_health": {"decision_without_issue": {"older_than_days": 5}}}
    await db_session.flush()
    titles = [r.finding.title for r in (await _report(db_session, world, "viewer", "decision_without_issue")).items]
    assert titles == ["Use queues", "Young"]


# -- orphan_page ---------------------------------------------------------------------------------


async def test_orphans_are_top_level_unlinked_pages_other_than_home(db_session: AsyncSession, world: World) -> None:
    lonely = await add_page(db_session, world, "Lonely", edited=at("2026-11-01"))
    parent = await add_page(db_session, world, "Guides", edited=at("2026-11-01"))
    await add_page(db_session, world, "Child", edited=at("2026-11-02"), parent=parent)
    await add_page(db_session, world, "Index", "Start at [[Guides]].", edited=at("2026-11-03"), parent=parent)
    from_trash = await add_page(db_session, world, "Archive", edited=at("2026-11-01"))
    trashed = await add_page(db_session, world, "Old index", "See [[Archive]].", edited=at("2026-11-04"))
    trashed.deleted_at = at("2026-11-05")
    await add_page(db_session, world, "Self", "I am [[Self]].", edited=at("2026-11-01"))
    issue_linked = await add_page(db_session, world, "From issue", edited=at("2026-11-01"))
    issue = await add_issue(db_session, world, "Spec", description=f"See wiki:{world.prefix}/from-issue")
    await EntityLinkService().rebuild_source(db_session, "issue", issue.id)
    await db_session.flush()

    refs = set(_refs(await _report(db_session, world, "wiki_reader", "orphan_page"), "orphan_page"))
    assert refs == {world.page_ref(lonely), world.page_ref(from_trash), f"wiki:{world.prefix}/self"}
    assert world.page_ref(issue_linked) not in refs
    assert world.page_ref(world.home) not in refs  # type: ignore[arg-type]


# -- broken_link ---------------------------------------------------------------------------------


async def test_broken_links_per_issue_and_page_never_into_a_hidden_project(
    db_session: AsyncSession, world: World
) -> None:
    page = await add_page(
        db_session,
        world,
        "Links",
        f"See [[Missing page]], {world.prefix}-999 and {world.prefix}H-7.",
        edited=at("2026-11-01"),
    )
    issue = await add_issue(db_session, world, "Refs", description=f"Follows {world.prefix}B-55.")
    await EntityLinkService().rebuild_source(db_session, "issue", issue.id)
    await db_session.flush()

    result = await _report(db_session, world, "viewer", "broken_link")
    by_ref = {r.finding.subject_ref: r.finding for r in result.items}
    assert set(by_ref) == {world.page_ref(page), world.ref(issue)}
    assert by_ref[world.page_ref(page)].facts == {"targets": [f"{world.prefix}-999", "missing-page"], "count": 2}
    assert by_ref[world.ref(issue)].facts == {"targets": [f"{world.prefix}B-55"], "count": 1}
    assert by_ref[world.page_ref(page)].reason == "2 links point at items that do not exist or that you may not see"

    # The manager may read the hidden project, so its missing issue is a broken link to them.
    result = await _report(db_session, world, "manager", "broken_link")
    page_finding = next(r.finding for r in result.items if r.finding.subject_ref == world.page_ref(page))
    assert f"{world.prefix}H-7" in page_finding.facts["targets"]
    assert "Refs" not in [
        r.finding.title for r in (await _report(db_session, world, "wiki_reader", "broken_link")).items
    ]


async def test_a_link_to_a_hidden_issue_looks_like_a_missing_one(db_session: AsyncSession, world: World) -> None:
    secret = await add_issue(db_session, world, "Secret vendor terms", is_private=True)
    issue = await add_issue(db_session, world, "Refs", description=f"Follows {world.ref(secret)}.")
    await EntityLinkService().rebuild_source(db_session, "issue", issue.id)
    await db_session.flush()
    viewer = await _report(db_session, world, "viewer", "broken_link")
    assert [(r.finding.subject_ref, r.finding.facts["targets"]) for r in viewer.items] == [
        (world.ref(issue), [world.ref(secret)])
    ]
    assert _refs(await _report(db_session, world, "manager", "broken_link"), "broken_link") == []


async def test_a_private_comment_counts_only_for_who_may_read_it(db_session: AsyncSession, world: World) -> None:
    issue = await add_issue(db_session, world, "Commented")
    note = Journal(
        issue_id=issue.id,
        project_id=world.project.id,
        user_id=world.user("manager").id,
        notes=f"Private: {world.prefix}-777",
        is_private=True,
        sequence=1,
    )
    db_session.add(note)
    await db_session.flush()
    await EntityLinkService().rebuild_source(db_session, "journal", note.id)
    await db_session.flush()
    assert _refs(await _report(db_session, world, "viewer", "broken_link"), "broken_link") == []
    assert _refs(await _report(db_session, world, "editor", "broken_link"), "broken_link") == [world.ref(issue)]


# -- visibility ----------------------------------------------------------------------------------


async def test_a_private_issue_as_subject_or_evidence_is_absent_and_not_counted(
    db_session: AsyncSession, world: World
) -> None:
    secret = await add_issue(db_session, world, "Secret vendor terms", created=days_before(40), is_private=True)
    public = await add_issue(db_session, world, "Public feature", created=days_before(40))
    for issue in (secret, public):
        await finish(db_session, world, issue, when=days_before(10))
    page = await add_page(db_session, world, "Vendor notes", edited=days_before(30))
    await link(db_session, world, page, secret, "documents")
    # The page documents the secret issue, so only "other" is a private issue without docs.
    other = await add_issue(db_session, world, "Secret too", created=days_before(40), is_private=True)
    await finish(db_session, world, other, when=days_before(10))

    manager = await _report(db_session, world, "manager", "stale_page", "resolved_without_docs")
    viewer = await _report(db_session, world, "viewer", "stale_page", "resolved_without_docs")
    assert _refs(manager, "stale_page") == [world.page_ref(page)]
    assert _refs(viewer, "stale_page") == []
    assert set(_refs(manager, "resolved_without_docs")) == {world.ref(public), world.ref(other)}
    assert _refs(viewer, "resolved_without_docs") == [world.ref(public)]
    assert manager.totals == {"stale_page": 1, "resolved_without_docs": 2}
    assert viewer.totals == {"stale_page": 0, "resolved_without_docs": 1}


async def test_a_change_in_a_private_journal_counts_for_nobody(db_session: AsyncSession, world: World) -> None:
    page, issue = await _documented_page(db_session, world)
    await finish(db_session, world, issue, when=at("2026-11-20"))
    await db_session.execute(update(Journal).where(Journal.issue_id == issue.id).values(is_private=True))
    await db_session.flush()
    for who in ("viewer", "manager"):
        assert _refs(await _report(db_session, world, who, "stale_page"), "stale_page") == []


async def test_wiki_rules_need_the_wiki_and_issue_rules_need_the_tracker(
    db_session: AsyncSession, world: World
) -> None:
    await add_page(db_session, world, "Lonely", edited=at("2026-11-01"))
    feature = await add_issue(db_session, world, "Feature", created=days_before(40))
    await finish(db_session, world, feature, when=days_before(10))
    wiki_only = await _report(db_session, world, "wiki_reader")
    assert wiki_only.totals["resolved_without_docs"] == 0
    assert wiki_only.totals["orphan_page"] == 1


# -- dismissals ----------------------------------------------------------------------------------


async def test_fingerprint_is_the_same_for_every_reader_and_newer_evidence_moves_the_clock(
    db_session: AsyncSession, world: World
) -> None:
    page, issue = await _documented_page(db_session, world)
    secret = await add_issue(db_session, world, "Secret vendor terms", created=at("2026-11-01"), is_private=True)
    await link(db_session, world, page, secret, "documents")
    await finish(db_session, world, issue, when=at("2026-11-20"))
    await finish(db_session, world, secret, when=at("2026-11-22"))
    [first] = (await _report(db_session, world, "editor", "stale_page")).items
    [again] = (await _report(db_session, world, "editor", "stale_page")).items
    [managers] = (await _report(db_session, world, "manager", "stale_page")).items
    assert first.fingerprint == again.fingerprint == managers.fingerprint == knowledge_health.fingerprint(first.finding)
    assert first.finding.evidence_at == at("2026-11-20") and managers.finding.evidence_at == at("2026-11-22")
    await change_issue(db_session, world, issue, when=at("2026-11-26"), subject="Payment retries, final")
    [changed] = (await _report(db_session, world, "editor", "stale_page")).items
    assert changed.fingerprint == first.fingerprint and changed.finding.evidence_at == at("2026-11-26")
    assert page.id == changed.finding.subject_id


async def test_a_dismissal_holds_for_every_reader_and_hidden_changes_do_not_show(
    db_session: AsyncSession, world: World
) -> None:
    page, issue = await _documented_page(db_session, world)
    secret = await add_issue(db_session, world, "Secret vendor terms", created=at("2026-11-01"), is_private=True)
    await link(db_session, world, page, secret, "documents")
    await finish(db_session, world, issue, when=at("2026-11-20"))
    await finish(db_session, world, secret, when=at("2026-11-22"))
    ref = world.page_ref(page)
    await dismiss(db_session, world.user("manager"), world.project, "stale_page", ref, now=at("2026-11-23"))
    for who in ("viewer", "manager"):
        assert (await _report(db_session, world, who, "stale_page")).dismissed == {"stale_page": 1}

    # A change the viewer may not see brings it back for the manager only, and tells the viewer nothing.
    await change_issue(db_session, world, secret, when=at("2026-11-25"), subject="Secret vendor terms, v2")
    assert (await _report(db_session, world, "manager", "stale_page")).totals == {"stale_page": 1}
    viewer = await _report(db_session, world, "viewer", "stale_page", include_dismissed=True)
    assert viewer.totals == {"stale_page": 0} and [r.dismissed for r in viewer.items] == [True]

    # Dismissed again after the hidden change, by someone else: it holds for everyone.
    ref = world.page_ref(page)
    await dismiss(db_session, world.user("editor"), world.project, "stale_page", ref, now=at("2026-11-26"))
    for who in ("viewer", "manager", "editor"):
        assert (await _report(db_session, world, who, "stale_page")).totals == {"stale_page": 0}


async def test_a_dismissed_stale_page_comes_back_when_the_issue_changes_again(
    db_session: AsyncSession, world: World
) -> None:
    page, issue = await _documented_page(db_session, world)
    await finish(db_session, world, issue, when=at("2026-11-20"))
    row, finding = await dismiss(
        db_session,
        world.user("editor"),
        world.project,
        "stale_page",
        world.page_ref(page),
        "Still right",
        now=at("2026-11-21"),
    )
    assert row.subject_wiki_page_id == page.id and row.reason == "Still right"
    hidden = await _report(db_session, world, "editor", "stale_page")
    assert hidden.items == [] and hidden.totals["stale_page"] == 0 and hidden.dismissed["stale_page"] == 1
    listed = await _report(db_session, world, "editor", "stale_page", include_dismissed=True)
    [shown] = listed.items
    assert shown.dismissed and shown.dismissal is not None and shown.dismissal.dismissed_by == "khr_editor"
    assert shown.fingerprint == row.fingerprint == knowledge_health.fingerprint(finding)

    await change_issue(db_session, world, issue, when=at("2026-11-27"), status_id=world.statuses["new"].id)
    back = await _report(db_session, world, "editor", "stale_page")
    [returned] = back.items
    assert not returned.dismissed and returned.dismissal is not None
    assert back.totals["stale_page"] == 1 and back.dismissed["stale_page"] == 0


async def test_dismissing_twice_keeps_one_row(db_session: AsyncSession, world: World) -> None:
    from sqlalchemy import func, select

    from specivo.models.knowledge_health import KnowledgeFindingDismissal

    page = await add_page(db_session, world, "Lonely", edited=at("2026-11-01"))
    first, _ = await dismiss(db_session, world.user("editor"), world.project, "orphan_page", world.page_ref(page), "a")
    second, _ = await dismiss(
        db_session, world.user("manager"), world.project, "orphan_page", world.page_ref(page), "b"
    )
    assert first.id == second.id and second.reason == "b"
    count = await db_session.scalar(
        select(func.count())
        .select_from(KnowledgeFindingDismissal)
        .where(KnowledgeFindingDismissal.subject_wiki_page_id == page.id)
    )
    assert count == 1


# -- bounds --------------------------------------------------------------------------------------


async def test_a_rule_past_the_statement_timeout_is_reported_as_timed_out(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import func, select

    from specivo.services.knowledge_health_access import reader_access

    async def slow(ctx: knowledge_health.RuleContext) -> list[knowledge_health.Finding]:
        await ctx.fetch(select(func.pg_sleep(1)))
        return []

    monkeypatch.setattr(knowledge_health, "STATEMENT_TIMEOUT_MS", 50)
    rule = knowledge_health.Rule("slow_rule", ("issue",), slow, applies=lambda access: True)
    access = await reader_access(db_session, world.user("editor"), world.project)
    ctx = knowledge_health.RuleContext(db_session, access, knowledge_health.settings_of(world.project), NOW)
    assert await knowledge_health.run_rule(rule, ctx) is None
    # The session is usable afterwards: the savepoint took the cancelled statement and the timeout with it.
    assert await db_session.scalar(select(func.current_setting("statement_timeout"))) != "50ms"
    assert _refs(await _report(db_session, world, "editor", "orphan_page"), "orphan_page") == []
