"""Glossary REST API: CRUD and its codes, terms and clashes, filters and paging, the permission matrix,
mention counts per reader, promote and merge, and the "on behalf of" rule for agents.

Every request is made by a non-admin with their own API key (an admin would pass every
permission check and prove nothing). No AI provider is configured: extraction is never called.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.concept_extraction import ENABLED_SETTING
from specivo.services.glossary_terms import MAX_TERMS_PER_CONCEPT
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.glossary_world import World, base, build_glossary_world, call, create, extracted

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_glossary_world(db_session, "GLA")


async def _extraction_on(db: AsyncSession, world: World) -> None:
    world.project.settings = {**(world.project.settings or {}), ENABLED_SETTING: True}
    await db.commit()


def _error(resp) -> dict:
    return resp.json()["errors"][0]


async def _exists(db: AsyncSession, concept_id: int) -> bool:
    """Whether the concept row is still there (read from the database, not the session's identity map)."""
    return bool(await db.scalar(select(func.count()).where(EntityConcept.id == concept_id)))


def _terms(body: dict) -> list[tuple[str, bool]]:
    return [(t["term"], t["primary"]) for t in body["terms"]]


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------


async def test_a_concept_stores_its_name_and_aliases_and_a_clash_names_the_holder(client: AsyncClient, world: World):
    sso = await create(client, world)
    assert _terms(sso) == [("Single sign-on", True), ("SSO", False), ("OIDC login", False)]
    assert sso["curated"] is True and sso["ref"] == "concept:GLA/single sign-on"

    # Same alias in another case and width, and the other concept's name with spaces around it.
    for body in (
        {"name": "Login portal", "aliases": ["ｓｓｏ"]},
        {"name": "  SINGLE   sign-on "},
        {"name": "OIDC LOGIN"},
    ):
        resp = await call(client, world, "recorder", "POST", base(world), json=body)
        assert resp.status_code == 422, resp.text
        error = _error(resp)
        assert error["code"] == "glossary_term_taken"
        assert error["details"]["concept"] == "Single sign-on"
        assert "Single sign-on" in error["message"]


async def test_a_thai_term_is_stored_and_clashes_like_any_other(client: AsyncClient, world: World):
    login = await create(client, world, name="Sign in", aliases=["การเข้าสู่ระบบ"])
    assert ("การเข้าสู่ระบบ", False) in _terms(login)
    resp = await call(client, world, "recorder", "POST", base(world), json={"name": "　การเข้าสู่ระบบ "})
    assert resp.status_code == 422 and _error(resp)["code"] == "glossary_term_taken"


async def test_invalid_terms_and_the_concept_limit(client: AsyncClient, world: World):
    resp = await call(client, world, "recorder", "POST", base(world), json={"name": "Q"})
    assert resp.status_code == 422 and _error(resp)["code"] == "glossary_invalid_term"
    many = [f"Alias number {n}" for n in range(MAX_TERMS_PER_CONCEPT)]  # 50 aliases + the name = 51
    resp = await call(client, world, "recorder", "POST", base(world), json={"name": "Crowded", "aliases": many})
    assert resp.status_code == 422 and _error(resp)["code"] == "glossary_limit"


async def test_update_renames_to_an_alias_and_adds_and_removes_aliases(client: AsyncClient, world: World):
    sso = await create(client, world)
    url = f"{base(world)}{sso['id']}/"
    resp = await call(client, world, "recorder", "PATCH", url, json={"name": "sso", "add_aliases": ["Login portal"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # The alias becomes the name (as written now); the old name is gone unless kept.
    assert _terms(body) == [("sso", True), ("OIDC login", False), ("Login portal", False)]
    assert body["ref"] == "concept:GLA/sso"

    resp = await call(
        client,
        world,
        "recorder",
        "PATCH",
        url,
        json={"remove_aliases": ["oidc LOGIN"], "description": "Signing in once for every tool.", "kind": "feature"},
    )
    body = resp.json()
    assert _terms(body) == [("sso", True), ("Login portal", False)]
    assert body["description"] == "Signing in once for every tool." and body["kind"] == "feature"

    resp = await call(client, world, "recorder", "PATCH", url, json={"aliases": [], "description": None})
    assert _terms(resp.json()) == [("sso", True)] and resp.json()["description"] is None

    both = await call(client, world, "recorder", "PATCH", url, json={"aliases": ["A1"], "add_aliases": ["A2"]})
    assert both.status_code == 422


# ---------------------------------------------------------------------------
# CRUD codes, archive, paging and filters
# ---------------------------------------------------------------------------


async def test_crud_codes_and_archive_restore(client: AsyncClient, world: World):
    sso = await create(client, world)
    url = f"{base(world)}{sso['id']}/"
    assert (await call(client, world, "reader", "GET", url)).status_code == 200
    assert (await call(client, world, "reader", "GET", f"{base(world)}999999/")).status_code == 404

    assert (await call(client, world, "recorder", "DELETE", url)).status_code == 204
    listed = (await call(client, world, "reader", "GET", base(world))).json()
    assert listed["total_count"] == 0
    archived = (await call(client, world, "reader", "GET", base(world), params={"archived": "true"})).json()
    assert [c["id"] for c in archived["items"]] == [sso["id"]] and archived["items"][0]["archived"] is True
    # Its terms stay taken while it is archived.
    resp = await call(client, world, "recorder", "POST", base(world), json={"name": "sso"})
    assert resp.status_code == 422

    resp = await call(client, world, "recorder", "POST", f"{url}restore/")
    assert resp.status_code == 200 and resp.json()["archived"] is False
    assert (await call(client, world, "reader", "GET", base(world))).json()["total_count"] == 1


async def test_paging_and_filters(client: AsyncClient, world: World, db_session: AsyncSession):
    await create(client, world)
    await create(client, world, name="Billing gateway", kind="external_system", aliases=["Payments API"])
    await create(client, world, name="Audit log", aliases=[])
    await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    await _extraction_on(db_session, world)

    async def names(**params: object) -> tuple[list[str], int]:
        resp = await call(client, world, "reader", "GET", base(world), params=params)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        return [c["name"] for c in body["items"]], body["total_count"]

    assert await names() == (["Audit log", "Billing gateway", "Release train", "Single sign-on"], 4)
    assert await names(limit=2, offset=1) == (["Billing gateway", "Release train"], 4)
    assert await names(q="payments") == (["Billing gateway"], 1)
    assert await names(q="oidc") == (["Single sign-on"], 1)
    assert await names(kind="external_system") == (["Billing gateway"], 1)
    assert await names(curated="false") == (["Release train"], 1)
    assert (await names(curated="true"))[1] == 3


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


async def test_permission_matrix(client: AsyncClient, world: World, db_session: AsyncSession):
    sso = await create(client, world)
    other = await create(client, world, name="Audit log", aliases=[])
    url = f"{base(world)}{sso['id']}/"
    writes = [
        ("POST", base(world), {"json": {"name": "Release train"}}),
        ("PATCH", url, {"json": {"description": "x"}}),
        ("DELETE", url, {}),
        ("POST", f"{url}restore/", {}),
        ("POST", f"{url}promote/", {}),
        ("POST", f"{url}merge/", {"json": {"into": other["id"]}}),
    ]
    for who in ("reader", "wiki_reader"):
        assert (await call(client, world, who, "GET", base(world))).status_code == 200
        assert (await call(client, world, who, "GET", url)).status_code == 200
        assert (await call(client, world, who, "GET", f"{url}mentions/")).status_code == 200
        for method, path, kwargs in writes:
            resp = await call(client, world, who, method, path, **kwargs)
            assert resp.status_code == 403, (who, method, path, resp.text)
    for who in ("outsider", "scoped"):
        for method, path, kwargs in [("GET", base(world), {}), ("GET", url, {}), *writes]:
            resp = await call(client, world, who, method, path, **kwargs)
            assert resp.status_code == 404, (who, method, path, resp.text)
            assert "Single sign-on" not in resp.text
    unknown = await call(client, world, "outsider", "GET", "/api/v1/projects/ZZQX/glossary/")
    hidden = await call(client, world, "outsider", "GET", base(world))
    assert unknown.json()["errors"][0]["message"].replace("ZZQX", "GLA") == hidden.json()["errors"][0]["message"]
    # Nothing was written by the refused calls.
    assert (
        await db_session.scalar(
            select(func.count()).select_from(EntityConcept).where(EntityConcept.project_id == world.project.id)
        )
        == 2
    )


# ---------------------------------------------------------------------------
# What each reader sees
# ---------------------------------------------------------------------------


async def test_mention_counts_follow_what_the_reader_may_see(client: AsyncClient, world: World, db_session):
    sso = await create(client, world)
    db_session.add(
        ConceptMention(
            concept_id=sso["id"],
            source_issue_id=world.issues["secret"].id,
            passage="SSO",
            span_start=0,
            span_end=3,
            confidence=0.9,
            origin="llm",
        )
    )
    await db_session.commit()
    url = f"{base(world)}{sso['id']}/"

    # Extraction is off: the curated concept and its mention still show, to who may see the source.
    manager = (await call(client, world, "manager", "GET", url)).json()
    reader = (await call(client, world, "reader", "GET", url)).json()
    assert manager["mention_count"] == 1
    assert reader["mention_count"] == 0
    assert reader["name"] == "Single sign-on"
    listed = (await call(client, world, "reader", "GET", base(world))).json()
    assert [(c["name"], c["mention_count"]) for c in listed["items"]] == [("Single sign-on", 0)]

    mentions = (await call(client, world, "manager", "GET", f"{url}mentions/")).json()
    assert mentions["total_count"] == 1
    assert mentions["items"][0]["source"]["ref"] == world.ref("secret")
    hidden = (await call(client, world, "reader", "GET", f"{url}mentions/")).json()
    assert hidden == {"total_count": 0, "offset": 0, "limit": 25, "items": []}


async def test_an_extracted_concept_shows_only_with_extraction_on_and_a_visible_source(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    secret = await extracted(db_session, world, "Vendor terms", "vendor terms", {"secret": 0.9})
    shared = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    for who in ("manager", "reader"):
        assert (await call(client, world, who, "GET", f"{base(world)}{shared.id}/")).status_code == 404
    await _extraction_on(db_session, world)
    assert (await call(client, world, "reader", "GET", f"{base(world)}{shared.id}/")).status_code == 200
    assert (await call(client, world, "reader", "GET", f"{base(world)}{secret.id}/")).status_code == 404
    seen = (await call(client, world, "manager", "GET", f"{base(world)}{secret.id}/")).json()
    assert seen["curated"] is False and seen["mention_count"] == 1
    # The wiki reader may not see issues: an extracted concept found only in issues is hidden.
    assert (await call(client, world, "wiki_reader", "GET", f"{base(world)}{shared.id}/")).status_code == 404


# ---------------------------------------------------------------------------
# Promote and merge
# ---------------------------------------------------------------------------


async def test_promote_curates_an_extracted_concept_and_extraction_off_keeps_it(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    train = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    await _extraction_on(db_session, world)
    url = f"{base(world)}{train.id}/"
    patch = await call(client, world, "recorder", "PATCH", url, json={"description": "x"})
    assert patch.status_code == 422 and _error(patch)["code"] == "glossary_not_curated"

    resp = await call(client, world, "recorder", "POST", f"{url}promote/")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["curated"] is True and body["curated_at"] is not None
    assert body["curation"]["by"] == "gla_recorder"
    world.project.settings = {**world.project.settings, ENABLED_SETTING: False}
    await db_session.commit()
    again = (await call(client, world, "reader", "GET", url)).json()
    assert again["curated"] is True and again["mention_count"] == 1


async def test_merge_moves_mentions_collapses_duplicates_and_keeps_the_name_as_alias(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    open_id, secret_id = world.issues["open"].id, world.issues["secret"].id
    sso = await create(client, world)
    db_session.add(
        ConceptMention(
            concept_id=sso["id"],
            source_issue_id=open_id,
            passage="SSO",
            span_start=0,
            span_end=3,
            confidence=0.7,
            origin="llm",
        )
    )
    await db_session.commit()
    found = await extracted(db_session, world, "Login flow", "login flow", {"open": 0.95, "secret": 0.8})
    found_id = found.id
    await _extraction_on(db_session, world)

    resp = await call(client, world, "recorder", "POST", f"{base(world)}{found_id}/merge/", json={"into": sso["id"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _terms(body) == [("Single sign-on", True), ("SSO", False), ("OIDC login", False), ("Login flow", False)]
    db_session.expire_all()
    rows = (await db_session.execute(select(ConceptMention).where(ConceptMention.concept_id == sso["id"]))).scalars()
    by_source = {m.source_issue_id: m.confidence for m in rows}
    # One row per source: the surer one won on the open issue; the secret issue's moved over.
    assert by_source == {open_id: 0.95, secret_id: 0.8}
    assert await db_session.get(EntityConcept, found_id) is None
    assert (await call(client, world, "recorder", "GET", f"{base(world)}{found_id}/")).status_code == 404

    self_merge = await call(
        client, world, "recorder", "POST", f"{base(world)}{sso['id']}/merge/", json={"into": sso["id"]}
    )
    assert self_merge.status_code == 422 and _error(self_merge)["code"] == "glossary_merge_self"


async def test_a_merge_past_the_term_limit_changes_nothing(client: AsyncClient, world: World, db_session):
    full = await create(client, world, name="Crowded", aliases=[f"Alias {n}" for n in range(MAX_TERMS_PER_CONCEPT - 1)])
    extra = await create(client, world, name="Spare", aliases=["Spare two"])
    resp = await call(
        client, world, "recorder", "POST", f"{base(world)}{extra['id']}/merge/", json={"into": full["id"]}
    )
    assert resp.status_code == 422 and _error(resp)["code"] == "glossary_limit"
    db_session.expire_all()
    count = await db_session.scalar(select(func.count()).where(ConceptTerm.concept_id == full["id"]))
    assert count == MAX_TERMS_PER_CONCEPT
    assert await db_session.get(EntityConcept, extra["id"]) is not None


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


async def test_an_agent_curates_for_its_person_and_is_refused_for_one_without_the_permission(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    resp = await call(client, world, "agent_for_recorder", "POST", base(world), json={"name": "Release train"})
    assert resp.status_code == 201, resp.text
    curation = resp.json()["curation"]
    assert curation["origin"] == "agent" and curation["on_behalf_of"] == "gla_recorder"
    assert "on behalf of gla_recorder" in curation["label"]

    refused = await call(client, world, "agent_for_reader", "POST", base(world), json={"name": "Audit log"})
    assert refused.status_code == 403 and _error(refused)["code"] == "on_behalf_of_not_permitted"
    assert "Audit log" not in refused.text
    assert await db_session.scalar(select(func.count()).where(EntityConcept.name == "Audit log")) == 0

    loner = await call(client, world, "loner", "POST", base(world), json={"name": "Nightly build"})
    assert loner.json()["curation"]["autonomous"] is True

    audit = (
        await db_session.execute(
            only_own_audit_rows(
                select(SecurityAuditLog).where(SecurityAuditLog.event_type == "glossary_concept_created")
            )
        )
    ).scalars()
    rows = {row.user_id: row for row in audit}
    agent_row = rows[world.user("agent_for_recorder").id]
    assert agent_row.details["on_behalf_of"] == world.user("recorder").id
    assert agent_row.details["source"] == "api"
    assert "Release train" not in str(agent_row.details)
    assert rows[world.user("loner").id].details["autonomous"] is True


async def test_a_curated_concept_takes_over_a_hidden_extracted_one_without_showing_it(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    """An extracted concept found only in a private issue never blocks a name nor shows it exists."""
    hidden = await extracted(db_session, world, "Vendor terms", "vendor terms", {"secret": 0.9})
    hidden_id = hidden.id
    await _extraction_on(db_session, world)
    # The recorder may not see the private issue, so not the concept found in it.
    assert (await call(client, world, "recorder", "GET", base(world), params={"q": "vendor"})).json()[
        "total_count"
    ] == 0

    resp = await call(
        client, world, "recorder", "POST", base(world), json={"name": "Supplier contract", "aliases": ["VENDOR TERMS"]}
    )
    assert resp.status_code == 201, resp.text
    assert "Vendor terms" not in resp.text
    body = resp.json()
    assert body["mention_count"] == 0
    # The hidden concept is gone; its mention now counts, for who may see the issue, under the curated one.
    assert not await _exists(db_session, hidden_id)
    seen = (await call(client, world, "manager", "GET", f"{base(world)}{body['id']}/")).json()
    assert seen["mention_count"] == 1


async def test_with_extraction_off_a_curated_name_takes_over_the_extracted_concept(
    client: AsyncClient, world: World, db_session: AsyncSession
):
    """Extraction off hides extracted concepts from everyone; their names stay free for the glossary."""
    old = await extracted(db_session, world, "SSO", "sso", {"open": 0.9})
    old_id = old.id
    sso = await create(client, world)
    assert sso["mention_count"] == 1
    assert not await _exists(db_session, old_id)

    # An update takes over too: the rename lists the moved mentions among its changes.
    other = await extracted(db_session, world, "Login portal", "login portal", {"open": 0.8})
    other_id = other.id
    resp = await call(
        client, world, "recorder", "PATCH", f"{base(world)}{sso['id']}/", json={"add_aliases": ["login PORTAL"]}
    )
    assert resp.status_code == 200, resp.text
    assert not await _exists(db_session, other_id)
    audit = (
        await db_session.execute(
            only_own_audit_rows(
                select(SecurityAuditLog).where(SecurityAuditLog.event_type == "glossary_concept_updated")
            )
        )
    ).scalars()
    assert [row.details["changed"] for row in audit] == [["aliases", "mentions"]]


async def test_a_clash_on_the_name_points_at_the_name_field(client: AsyncClient, world: World):
    await create(client, world)
    resp = await call(client, world, "recorder", "POST", base(world), json={"name": "sso", "aliases": []})
    assert _error(resp)["field"] == "name" and _error(resp)["details"]["concept"] == "Single sign-on"
    resp = await call(client, world, "recorder", "POST", base(world), json={"name": "Login", "aliases": ["SSO"]})
    assert _error(resp)["field"] == "aliases"


async def test_only_a_curated_concept_is_archived(client: AsyncClient, world: World, db_session: AsyncSession):
    train = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    await _extraction_on(db_session, world)
    resp = await call(client, world, "recorder", "DELETE", f"{base(world)}{train.id}/")
    assert resp.status_code == 422 and _error(resp)["code"] == "glossary_not_curated"
    assert (await call(client, world, "reader", "GET", f"{base(world)}{train.id}/")).status_code == 200


async def test_merge_refusals(client: AsyncClient, world: World, db_session: AsyncSession):
    sso = await create(client, world)
    audit = await create(client, world, name="Audit log", aliases=[])
    secret = await extracted(db_session, world, "Vendor terms", "vendor terms", {"secret": 0.9})
    train = await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    secret_id, train_id = secret.id, train.id
    await _extraction_on(db_session, world)
    url = f"{base(world)}{sso['id']}/merge/"

    # Reading but not curating: 403 whatever ``into`` names.
    for into in (audit["id"], secret_id, 999_999):
        assert (await call(client, world, "reader", "POST", url, json={"into": into})).status_code == 403
    hidden = await call(client, world, "recorder", "POST", url, json={"into": secret_id})
    assert hidden.status_code == 404 and "Vendor terms" not in hidden.text
    extracted_into = await call(client, world, "recorder", "POST", url, json={"into": train_id})
    assert extracted_into.status_code == 422 and _error(extracted_into)["code"] == "glossary_not_curated"
    await call(client, world, "recorder", "DELETE", f"{base(world)}{audit['id']}/")
    archived = await call(client, world, "recorder", "POST", url, json={"into": audit["id"]})
    assert archived.status_code == 422 and _error(archived)["code"] == "glossary_archived"
    too_big = await call(client, world, "recorder", "POST", url, json={"into": 2**40})
    assert too_big.status_code == 422
    assert (await call(client, world, "reader", "GET", f"{base(world)}{2**40}/")).status_code == 422


async def test_a_merge_is_audited_with_ids_and_counts_only(client: AsyncClient, world: World, db_session):
    sso = await create(client, world)
    flow = await extracted(db_session, world, "Login flow", "login flow", {"open": 0.9})
    flow_id = flow.id
    await _extraction_on(db_session, world)
    resp = await call(client, world, "recorder", "POST", f"{base(world)}{flow_id}/merge/", json={"into": sso["id"]})
    assert resp.status_code == 200, resp.text
    rows = (
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(SecurityAuditLog.event_type == "glossary_concept_merged")
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    details = rows[0].details
    assert details["concept"] == flow_id and details["into"] == sso["id"]
    assert details["terms"] == 1 and details["mentions"] == 1
    assert "Login flow" not in str(details)


async def test_a_merge_keeps_the_merged_concepts_description_and_kind(client: AsyncClient, world: World, db_session):
    target = await create(client, world, name="Single sign-on", aliases=[])
    described = await create(client, world, name="Login portal", aliases=[], kind="feature", description="Portal.")
    url = f"{base(world)}{described['id']}/merge/"

    resp = await call(client, world, "recorder", "POST", url, json={"into": target["id"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # The target had no description and the default kind: both come from the merged concept.
    assert body["description"] == "Portal." and body["kind"] == "feature"

    other = await create(client, world, name="Auth gateway", aliases=[], kind="external_system", description="Edge.")
    resp = await call(
        client, world, "recorder", "POST", f"{base(world)}{other['id']}/merge/", json={"into": target["id"]}
    )
    body = resp.json()
    # Both had a description: the merged one is appended under a separator; a chosen kind stays.
    assert body["description"] == "Portal.\n\n---\n\nEdge." and body["kind"] == "feature"

    rows = (
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog)
                    .where(SecurityAuditLog.event_type == "glossary_concept_merged")
                    .order_by(SecurityAuditLog.id)
                )
            )
        )
        .scalars()
        .all()
    )
    assert [r.details["kept"] for r in rows] == [["description", "kind"], ["description"]]
    assert "Portal" not in str([r.details for r in rows]) and "Edge" not in str([r.details for r in rows])


async def test_a_merge_whose_description_would_pass_the_limit_changes_nothing(
    client: AsyncClient, world: World, db_session
):
    from specivo.services.glossary_terms import DESCRIPTION_MAX

    target = await create(client, world, name="Single sign-on", aliases=[], description="a" * (DESCRIPTION_MAX - 5))
    source = await create(client, world, name="Login portal", aliases=[], description="b" * 10)
    resp = await call(
        client, world, "recorder", "POST", f"{base(world)}{source['id']}/merge/", json={"into": target["id"]}
    )
    assert resp.status_code == 422 and _error(resp)["code"] == "glossary_limit"
    assert await _exists(db_session, source["id"])
    again = (await call(client, world, "recorder", "GET", f"{base(world)}{target['id']}/")).json()
    assert again["description"] == "a" * (DESCRIPTION_MAX - 5)


async def test_a_merge_does_not_carry_over_the_kind_the_model_guessed(client: AsyncClient, world: World, db_session):
    target = await create(client, world, name="Single sign-on", aliases=[])
    found = await extracted(db_session, world, "Login flow", "login flow", {"open": 0.9}, kind="external_system")
    found_id = found.id
    await _extraction_on(db_session, world)
    resp = await call(client, world, "recorder", "POST", f"{base(world)}{found_id}/merge/", json={"into": target["id"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["kind"] == "term"
