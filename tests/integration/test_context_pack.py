"""Context pack, service and database: the neighbourhood, its order, the budget, excerpts and visibility.

Built on the link review cast (``link_review_helpers``): project ``<P>H`` with
concept extraction on, Alex (may edit) and Priya (may only read), both
non-admin members. Typed links are rows the way an accepted suggestion stores
them (origin ``similarity``, confirmed by the decider); timestamps are set
explicitly where the order depends on them. No embedding model is the default
here (AI level 0), and calling the embedder fails the test.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention, EntityConcept
from specivo.models.decision import Decision, DecisionLink
from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.services import context_pack
from specivo.services.who_knows import ref_neighbourhood
from tests.integration.link_graph_helpers import comment, grant, issue, page, rebuild
from tests.integration.link_review_helpers import Cast, build_cast, mention

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
RECENT = NOW - timedelta(days=10)


@pytest.fixture
async def cast(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Cast:
    """The cast of ``CPK``, with no default embedding model and an embedder that must not be called."""
    from sqlalchemy import select

    for model in (await db_session.execute(select(EmbeddingModel).where(EmbeddingModel.is_default))).scalars():
        model.is_default = False
    await db_session.flush()

    async def _no_model_call(*_args, **_kwargs):
        raise AssertionError("the context pack never calls an embedding model")

    monkeypatch.setattr("specivo.services.embedding_service.EmbeddingService.generate_embedding", _no_model_call)
    return await build_cast(db_session, "CPK")


async def typed_link(db: AsyncSession, cast: Cast, source: WikiPage, target: Issue, link_type: str) -> EntityLink:
    """A typed link from a page to an issue, as accepting a suggested link stores it."""
    home = cast.world.home
    link = EntityLink(
        source_type="wiki_page",
        source_wiki_page_id=source.id,
        source_project_id=home.id,
        kind=KIND_TYPED_LINK,
        target_type="issue",
        target_issue_id=target.id,
        target_project_id=target.project_id,
        target_ref=target.display_key,
        link_type=link_type,
        origin="similarity",
        origin_detail="mock-model",
        created_by_id=cast.alex.id,
        confirmed_by_id=cast.alex.id,
        confirmed_at=RECENT,
    )
    db.add(link)
    await db.commit()
    return link


async def relation(db: AsyncSession, cast: Cast, source: Issue, target: Issue, kind: str) -> None:
    db.add(
        IssueRelation(
            issue_from_id=source.id,
            issue_to_id=target.id,
            relation_type=kind,
            origin="person",
            created_by_id=cast.alex.id,
        )
    )
    await db.commit()


async def decision(db: AsyncSession, cast: Cast, number: int, title: str, statement: str, source: Issue) -> Decision:
    row = Decision(
        project_id=cast.world.home.id,
        number=number,
        title=title,
        statement=statement,
        author_id=cast.alex.id,
        source_issue_id=source.id,
        origin="person",
        created_by_id=cast.alex.id,
    )
    db.add(row)
    await db.commit()
    return row


async def stamp(db: AsyncSession, *items: Issue | WikiPage | Decision, at: datetime = RECENT) -> None:
    """Set the last change of *items* explicitly (the transaction's now() is the same for all rows anyway)."""
    for item in items:
        await db.execute(update(type(item)).where(type(item).id == item.id).values(updated_at=at))
    await db.commit()


async def pack(db: AsyncSession, reader: User, ref: str, **kwargs) -> dict:
    built = await context_pack.build(db, reader, ref, now=NOW, **kwargs)
    return built.as_dict()


def section(data: dict, name: str) -> dict:
    return next(s for s in data["sections"] if s["name"] == name)


def refs(data: dict, name: str) -> list[str]:
    return [item["ref"] for item in section(data, name)["items"]]


def by_rank(data: dict) -> list[str]:
    ranked = [item for s in data["sections"] for item in s["items"] if item["rank"] is not None]
    return [item["ref"] for item in sorted(ranked, key=lambda item: item["rank"])]


async def _scenario(db: AsyncSession, cast: Cast) -> dict:
    """Criterion 1: a documenting page, a decision, a blocker, a text-linked page and a similar issue."""
    world = cast.world
    home = world.home
    root = await issue(db, world, home, "Payment retries", "Retry failed payments. See [[Ledger notes]].")
    spec = await page(
        db,
        world,
        home,
        "Retry policy",
        f"Intro about payments.\n\n## Backoff\nBackoff doubles each time, see {root.display_key}.\n\n## Other\nNone.",
    )
    ledger = await page(db, world, home, "Ledger notes", "The ledger keeps every attempt.")
    blocker = await issue(db, world, home, "Gateway timeouts", "The gateway times out under load.")
    similar = await issue(db, world, home, "Payment retry dashboard", "Retry failed payments faster.")
    await typed_link(db, cast, spec, root, "documents")
    await relation(db, cast, blocker, root, "blocks")
    chosen = await decision(db, cast, 1, "Retry three times", "We retry a failed payment three times.", root)
    await rebuild(db, root, spec, ledger)
    await stamp(db, root, spec, ledger, blocker, similar, chosen)
    return {"root": root, "spec": spec, "ledger": ledger, "blocker": blocker, "similar": similar, "decision": chosen}


async def test_criterion_one_order_without_a_model(db_session, cast):
    items = await _scenario(db_session, cast)
    home = cast.world.home
    data = await pack(db_session, cast.priya, items["root"].display_key, budget_tokens=20_000)

    spec, ledger = f"wiki:{home.key}/retry-policy", f"wiki:{home.key}/ledger-notes"
    decision_ref = f"decision:{home.key}/1"
    assert by_rank(data)[:2] == sorted([decision_ref, spec])  # 1.0 each: ties by ref
    assert by_rank(data)[2:] == [items["blocker"].display_key, ledger]
    assert refs(data, "specs") == [spec, ledger]
    assert refs(data, "decisions") == [decision_ref]
    assert refs(data, "issues") == [items["blocker"].display_key]
    assert items["similar"].display_key not in json.dumps(data)
    assert "suggested" not in [s["name"] for s in data["sections"]]
    assert data["ai_level"] == 0 and data["token_estimate"] == "chars/4"

    first = section(data, "specs")["items"][0]
    assert first["why"] == ["typed_link:documented_by"]  # the page documents the root
    assert first["provenance"]["origin"] == "similarity" and first["state"] == "confirmed"
    assert first["excerpt"] == f"Backoff Backoff doubles each time, see {items['root'].display_key}."
    assert first["tokens"] > 0 and first["url"] == f"/projects/{home.key}/wiki/retry-policy/"
    assert section(data, "specs")["items"][1]["why"] == ["wiki_link"]
    assert section(data, "specs")["items"][1]["excerpt"] == "The ledger keeps every attempt."
    assert section(data, "issues")["items"][0]["why"] == ["relation:blocked"]
    assert section(data, "issues")["items"][0]["excerpt"] == "The gateway times out under load."
    assert section(data, "decisions")["items"][0]["excerpt"] == "We retry a failed payment three times."
    assert section(data, "decisions")["items"][0]["why"] == ["decided_in"]
    assert data["used_tokens"] == sum(i["tokens"] for s in data["sections"] for i in s["items"])
    assert all(s["omitted"] == 0 for s in data["sections"])
    assert data["subject"]["ref"] == items["root"].display_key and data["reader"] == cast.priya.login


async def test_the_same_call_twice_gives_the_same_pack(db_session, cast):
    items = await _scenario(db_session, cast)
    first = await pack(db_session, cast.priya, items["root"].display_key)
    second = await pack(db_session, cast.priya, items["root"].display_key)
    first.pop("generated_at")
    second.pop("generated_at")
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


async def test_a_small_budget_drops_the_lower_ranked_items_and_counts_them(db_session, cast):
    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Root", "See " + " ".join(f"[[Note {n}]]" for n in range(6)))
    for n in range(6):
        await page(db_session, world, home, f"Note {n}", f"Note {n} body. " + "Padding words here. " * 20)
    await rebuild(db_session, root)

    roomy = await pack(db_session, cast.priya, root.display_key, budget_tokens=20_000)
    assert refs(roomy, "specs") == [f"wiki:{home.key}/note-{n}" for n in range(6)]
    tight = await pack(db_session, cast.priya, root.display_key, budget_tokens=500)
    kept = refs(tight, "specs")
    # The specs share (35 % of 500, plus nothing carried) holds the first notes only, best (then by ref) first.
    assert kept == [f"wiki:{home.key}/note-{n}" for n in range(len(kept))]
    assert 0 < len(kept) < 6 and section(tight, "specs")["omitted"] == 6 - len(kept)
    assert tight["used_tokens"] <= 500


async def test_two_hops_only_over_typed_links_decisions_and_parent_child(db_session, cast):
    world, home = cast.world, cast.world.home
    parent = await issue(db_session, world, home, "Parent work", "Parent text names [[Far note]].")
    root = await issue(db_session, world, home, "Child work", "Child text names [[Near note]].")
    root.parent_id = parent.id
    await db_session.commit()
    spec = await page(db_session, world, home, "Parent spec", "Spec of the parent.")
    await page(db_session, world, home, "Far note", "Only text-linked from the parent.")
    near = await page(db_session, world, home, "Near note", "Text-linked from the root.")
    behind = await issue(db_session, world, home, "Behind the note", "Reached over a text link only.")
    await typed_link(db_session, cast, spec, parent, "implements")
    await typed_link(db_session, cast, near, behind, "documents")
    await rebuild(db_session, parent, root)

    data = await pack(db_session, cast.priya, root.display_key, budget_tokens=20_000)
    specs = {item["ref"]: item for item in section(data, "specs")["items"]}
    # The spec implements the parent: the step from the parent is "implemented_by".
    assert specs[f"wiki:{home.key}/parent-spec"]["why"] == ["parent", "typed_link:implemented_by"]
    assert specs[f"wiki:{home.key}/parent-spec"]["hop"] == 2
    assert f"wiki:{home.key}/far-note" not in specs  # parent -> text link: not a second hop
    assert behind.display_key not in refs(data, "issues")  # text link -> typed link: not a second hop
    assert refs(data, "issues") == [parent.display_key]


async def test_the_newer_of_two_equal_neighbours_ranks_first(db_session, cast):
    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Root", "See [[Alpha]] and [[Beta]].")
    alpha = await page(db_session, world, home, "Alpha", "Older page.")
    beta = await page(db_session, world, home, "Beta", "Newer page.")
    await rebuild(db_session, root)
    await stamp(db_session, alpha, at=NOW - timedelta(days=400))
    await stamp(db_session, beta, at=NOW - timedelta(days=5))

    data = await pack(db_session, cast.priya, root.display_key)
    assert refs(data, "specs") == [f"wiki:{home.key}/beta", f"wiki:{home.key}/alpha"]


async def test_an_unconfirmed_llm_mention_ranks_below_a_confirmed_one_and_a_rejected_one_is_absent(db_session, cast):
    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Checkout", "Ledger, Gateway and Vault are named here.")
    confirmed = await mention(db_session, root, "Ledger", confidence=0.95)
    confirmed.confirmed_at, confirmed.confirmed_by_id = RECENT, cast.alex.id
    await mention(db_session, root, "Gateway", confidence=0.95)
    rejected = await mention(db_session, root, "Vault", confidence=0.99)
    rejected.rejected_at = RECENT
    await db_session.commit()
    await db_session.execute(update(ConceptMention).values(created_at=RECENT))
    await db_session.commit()

    data = await pack(db_session, cast.priya, root.display_key)
    glossary = section(data, "glossary")["items"]
    assert [item["title"] for item in glossary] == ["Ledger", "Gateway"]
    assert glossary[0]["score"] > glossary[1]["score"] > 0
    assert [item["state"] for item in glossary] == ["confirmed", "unconfirmed (llm)"]
    assert glossary[0]["excerpt"] == "Ledger"  # the root's own passage
    assert "Vault" not in json.dumps(data)


async def test_with_concept_extraction_off_the_glossary_lists_curated_concepts_only(db_session, cast):
    from specivo.core.utils import utcnow
    from specivo.services.concept_extraction import ENABLED_SETTING

    world, home = cast.world, cast.world.home
    root = await issue(db_session, world, home, "Root", "Ledger and Gateway are named here.")
    curated = await mention(db_session, root, "Ledger", confidence=0.95)
    await mention(db_session, root, "Gateway", confidence=0.95)
    concept = await db_session.get(EntityConcept, curated.concept_id)
    assert concept is not None
    concept.curated_at = utcnow()
    home.settings = {**home.settings, ENABLED_SETTING: False}
    await db_session.commit()

    data = await pack(db_session, cast.priya, root.display_key)
    assert [item["title"] for item in section(data, "glossary")["items"]] == ["Ledger"]
    assert not [gap for gap in data["gaps"] if gap["section"] == "glossary"]


async def test_people_rank_the_assignee_and_the_switched_on_edges(db_session, cast):
    world, home = cast.world, cast.world.home
    home.settings = {**home.settings, "graph_people_edges": ["author"]}
    await db_session.commit()
    root = await issue(db_session, world, home, "Root")
    root.assigned_to_id = cast.alex.id
    root.author_id = cast.priya.id
    await db_session.commit()

    data = await pack(db_session, cast.priya, root.display_key)
    people = section(data, "people")["items"]
    assert [(p["ref"], p["why"]) for p in people] == [
        (f"user:{cast.alex.login}", ["assigned_to"]),
        (f"user:{cast.priya.login}", ["authored"]),
    ]
    assert all(p["rank"] is None for p in people)


async def test_a_decision_can_be_the_root(db_session, cast):
    world, home = cast.world, cast.world.home
    source = await issue(db_session, world, home, "Where it was decided", "Discussion.")
    chosen = await decision(db_session, cast, 7, "Use the ledger", "Every attempt goes to the ledger.", source)
    spec = await page(db_session, world, home, "Ledger design", "How the ledger works.")
    db_session.add(
        DecisionLink(decision_id=chosen.id, link_type="documented_in", target_wiki_page_id=spec.id, origin="person")
    )
    await db_session.commit()

    data = await pack(db_session, cast.priya, f"decision:{home.key}/7")
    assert data["subject"]["type"] == "decision"
    assert refs(data, "issues") == [source.display_key]
    assert section(data, "specs")["items"][0]["why"] == ["decision_link:documented_in"]


async def test_as_of_reads_what_existed_then(db_session, cast):
    from specivo.core.time_window import parse_window

    items = await _scenario(db_session, cast)
    data = await pack(db_session, cast.priya, items["root"].display_key, window=parse_window(as_of="2000-01-01"))
    assert data["window"] == {"as_of": "2000-01-01T00:00:00+00:00"}
    assert data["as_of_semantics"] == "created_before"
    assert all(not s["items"] for s in data["sections"] if s["name"] != "people")


# -- visibility ----------------------------------------------------------------------


async def _secret_world(db: AsyncSession, cast: Cast) -> dict:
    """A root linked to a private issue, a page of a wiki Priya cannot read, and a page named only in a private note."""
    world, home, hidden = cast.world, cast.world.home, cast.world.hidden
    root = await issue(db, world, home, "Root", f"See [[{hidden.key}:Secret plan]] and [[Open page]].")
    secret = await issue(db, world, home, "SECRETISSUE subject", "SECRETBODY text", private=True)
    await relation(db, cast, root, secret, "relates")
    await page(db, world, hidden, "Secret plan", f"SECRETPAGE names {root.display_key}.")
    await page(db, world, home, "Open page", "Open text.")
    await page(db, world, home, "Note page", "NOTEPAGE text.")
    note = await comment(db, world, root, "PRIVATENOTE see [[Note page]]", private=True)
    await rebuild(db, root, note)
    # Alex may see the private issue (his own) and read the hidden project's wiki; Priya neither.
    await grant(db, cast.alex, hidden, ["view_wiki"])
    secret.assigned_to_id = cast.alex.id  # a private issue is visible to its assignee only
    await db.commit()
    return {"root": root, "secret": secret}


async def test_nothing_hidden_appears_in_any_section_excerpt_or_count(db_session, cast):
    items = await _secret_world(db_session, cast)
    root = items["root"].display_key
    hidden: Project = cast.world.hidden

    alex = await pack(db_session, cast.alex, root, budget_tokens=20_000)
    assert items["secret"].display_key in refs(alex, "issues")
    assert f"wiki:{hidden.key}/secret-plan" in refs(alex, "specs")

    for budget in (500, 20_000):
        priya = await pack(db_session, cast.priya, root, budget_tokens=budget)
        text = json.dumps(priya)
        for canary in ("SECRET", items["secret"].display_key, hidden.key, "PRIVATENOTE", "NOTEPAGE", "note-page"):
            assert canary not in text, canary
        visible = {s["name"]: len(s["items"]) + s["omitted"] for s in priya["sections"]}
        assert visible["issues"] == 0 and visible["specs"] == 1  # only the open page counts
    # The private note is not readable by either member: its link counts for neither.
    assert "note-page" not in json.dumps(alex)


async def test_a_hidden_root_answers_like_a_missing_one(db_session, cast):
    from specivo.core.exceptions import NotFoundError

    items = await _secret_world(db_session, cast)
    home, hidden = cast.world.home, cast.world.hidden
    answers = []
    for ref in (
        items["secret"].display_key,
        f"{home.key}-9999",
        f"wiki:{hidden.key}/secret-plan",
        f"wiki:{hidden.key}/nope",
    ):
        with pytest.raises(NotFoundError) as caught:
            await context_pack.build(db_session, cast.priya, ref)
        answers.append((caught.value.status_code, caught.value.code))
    assert len(set(answers)) == 1


async def test_who_knows_reads_the_ranked_neighbourhood(db_session, cast):
    items = await _scenario(db_session, cast)
    hood = await ref_neighbourhood(db_session, cast.priya, cast.world.home, items["root"].display_key)
    assert hood[0] == ("issue", items["root"].id)
    assert hood[1:] == [
        ("wiki_page", items["spec"].id),
        ("issue", items["blocker"].id),
        ("wiki_page", items["ledger"].id),
    ]


async def test_the_anonymous_reader_gets_no_people_and_no_names_in_provenance(db_session, cast):
    from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
    from specivo.services.anonymous_user_service import get_anonymous_user

    items = await _scenario(db_session, cast)
    home = cast.world.home
    home.is_public = True
    home.settings = {**home.settings, "graph_people_edges": ["author"]}
    items["root"].assigned_to_id = cast.alex.id
    await set_anonymous_permissions(db_session, home, ["view_issues", "view_wiki"], cast.world.admin)
    await set_anonymous_access_enabled(db_session, True, cast.world.admin, confirmed_projects=[home.key])
    await db_session.commit()
    anonymous = await get_anonymous_user(db_session)
    assert anonymous is not None

    data = await pack(db_session, anonymous, items["root"].display_key)
    assert data["reader"] == "anonymous"
    assert section(data, "people")["items"] == []
    text = json.dumps(data)
    assert cast.alex.login not in text and cast.world.admin.login not in text
    assert refs(data, "specs")  # the items themselves are there


async def test_as_of_quotes_the_page_as_it_was_and_drops_text_changed_since(db_session, cast):
    from specivo.core.time_window import parse_window
    from specivo.models.entity_link import EntityLink as Link
    from specivo.models.wiki import WikiContent

    world, home = cast.world, cast.world.home
    then = datetime(2020, 1, 1, tzinfo=UTC)
    root = await issue(db_session, world, home, "Root", "See [[Old page]].")
    other = await issue(db_session, world, home, "Other", "Rewritten later.")
    await relation(db_session, cast, root, other, "relates")
    old = await page(db_session, world, home, "Old page", f"First words about {root.display_key}.")
    await rebuild(db_session, root)
    for model, ids in ((Issue, [root.id, other.id]), (WikiPage, [old.id])):
        await db_session.execute(update(model).where(model.id.in_(ids)).values(created_at=then))
    await db_session.execute(update(WikiContent).where(WikiContent.page_id == old.id).values(created_at=then))
    await db_session.execute(update(Link).where(Link.source_issue_id == root.id).values(created_at=then))
    await db_session.execute(
        update(IssueRelation).where(IssueRelation.issue_from_id == root.id).values(created_at=then)
    )
    db_session.add(WikiContent(page_id=old.id, author_id=world.admin.id, text="LATERTEXT only.", version=2))
    await db_session.commit()

    data = await pack(db_session, cast.priya, root.display_key, window=parse_window(as_of="2021-01-01"))
    specs = section(data, "specs")["items"]
    assert [item["ref"] for item in specs] == [f"wiki:{home.key}/old-page"]
    assert specs[0]["excerpt"] == f"First words about {root.display_key}."
    assert specs[0]["updated_at"] == then.isoformat()  # its own last change is later: the link's time
    issues = section(data, "issues")["items"]
    assert [item["ref"] for item in issues] == [other.display_key] and issues[0]["excerpt"] == ""
    assert "LATERTEXT" not in json.dumps(data) and "Rewritten" not in json.dumps(data)
    assert {"section": "suggested", "code": "as_of"} in data["gaps"]


async def test_without_a_model_the_suggested_section_is_a_gap(db_session, cast):
    root = await issue(db_session, cast.world, cast.world.home, "Root")
    data = await pack(db_session, cast.priya, root.display_key, sections=["suggested"])
    assert data["sections"] == [] and data["gaps"] == [{"section": "suggested", "code": "ai_level_0"}]


async def test_an_anonymous_reader_gets_not_found_for_a_private_wiki_and_a_missing_one(db_session, cast):
    from specivo.core.exceptions import NotFoundError
    from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
    from specivo.services.anonymous_user_service import get_anonymous_user

    home, hidden = cast.world.home, cast.world.hidden
    await page(db_session, cast.world, hidden, "Secret plan", "Hidden.")
    home.is_public = True
    await set_anonymous_permissions(db_session, home, ["view_issues", "view_wiki"], cast.world.admin)
    await set_anonymous_access_enabled(db_session, True, cast.world.admin, confirmed_projects=[home.key])
    await db_session.commit()
    anonymous = await get_anonymous_user(db_session)
    assert anonymous is not None
    answers = []
    for ref in (f"wiki:{hidden.key}/secret-plan", "wiki:NOPE/secret-plan", f"wiki:{home.key}/nope"):
        with pytest.raises(NotFoundError) as caught:
            await context_pack.build(db_session, anonymous, ref)
        answers.append((caught.value.status_code, caught.value.code))
    assert len(set(answers)) == 1
