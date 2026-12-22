"""Provenance of relations, accepted suggestions and history entries, read back from the database.

Who made a relation (a person, an agent through a person's key, a service
account working for somebody or for nobody) and for whom is stored on the row
and on both history entries. A service account is refused what the person it
works for could not do. The agent cases run with non-admin users: an
administrator bypasses every check, and a personal key, where actor and person
are the same, could never trip the guard.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.auth import ApiKey
from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.link_suggestion import METHOD_EMBEDDING, EntitySuggestion, pair_key
from specivo.models.project import EnabledModule
from specivo.models.relation import IssueRelation
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.services import acting_principal
from specivo.services.acting_principal import OnBehalfOfError
from specivo.services.agent_session_service import AgentSessionService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.cross_project_suggestions import SETTING, set_instance_opt_in
from specivo.services.link_suggestion_decisions import decide
from specivo.services.link_suggestion_policy import METHOD_SETTING
from specivo.services.link_suggestion_service import item_info
from specivo.services.provenance import describe
from specivo.services.relation_service import RelationService
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page
from tests.integration.link_suggestion_helpers import default_model
from tests.integration.link_suggestion_helpers import key as item_key

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_RELATING = ["view_issues", "view_wiki", "manage_issue_relations", "edit_issues", "manage_wiki"]
_relations = RelationService()


@dataclass
class Cast:
    world: World
    alex: User  # a person who may link issues in ``home``
    priya: User  # a person who may only view issues
    bot: User  # a service account working for Alex
    loner: User  # a service account working for nobody
    a: Issue
    b: Issue
    secret: Issue  # private, assigned to the bot: the bot sees it, Alex does not


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    world = await build_world(db_session, "LPV")
    world.home.settings = {**world.home.settings, METHOD_SETTING: METHOD_EMBEDDING}
    alex = UserFactory.build(login="lpv_alex", status="active")
    priya = UserFactory.build(login="lpv_priya", status="active")
    db_session.add_all([alex, priya])
    await db_session.flush()
    bot = ServiceAccountFactory.build(login="lpv_bot", status="active", works_for_id=alex.id)
    loner = ServiceAccountFactory.build(login="lpv_loner", status="active")
    db_session.add_all([bot, loner])
    await db_session.commit()
    for user in (alex, bot, loner):
        await grant(db_session, user, world.home, _RELATING)
    await grant(db_session, priya, world.home, ["view_issues", "view_wiki"])
    a = await issue(db_session, world, world.home, "Alpha")
    b = await issue(db_session, world, world.home, "Beta")
    secret = await issue(db_session, world, world.home, "Quiet harbour plan", private=True)
    secret.assigned_to_id = bot.id
    await db_session.commit()
    return Cast(world, alex, priya, bot, loner, a, b, secret)


async def _key(db: AsyncSession, user: User) -> tuple[ApiKey, int]:
    key, _raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    agent_session = await AgentSessionService().get_or_create_session(db, key.id, user.id)
    await db.commit()
    return key, agent_session.id


@contextmanager
def _through(user: User, key: ApiKey, agent_session_id: int) -> Iterator[None]:
    """Run a block as the authenticated call of *user* with *key* would."""
    with acting_principal.bound(acting_principal.resolve(user, key, agent_session_id)):
        yield


async def _relation_journals(db: AsyncSession, *issues: Issue) -> list[Journal]:
    rows = await db.execute(
        select(Journal).where(Journal.issue_id.in_([i.id for i in issues])).order_by(Journal.id.desc()).limit(2)
    )
    return list(rows.scalars())


class TestRelationOrigin:
    async def test_a_person_in_the_browser(self, db_session, cast):
        with acting_principal.signed_in(cast.alex.id):
            relation = await _relations.create(db_session, cast.a, cast.b, "blocks", actor=cast.alex)
        await db_session.commit()
        await db_session.refresh(relation)
        assert (relation.origin, relation.created_by_id, relation.created_via_api_key_id) == (
            "person",
            cast.alex.id,
            None,
        )
        assert relation.created_on_behalf_of_id is None
        assert describe(relation)["confirmation"] == "explicit"
        assert describe(relation)["acting"] == "not_applicable"
        for journal in await _relation_journals(db_session, cast.a, cast.b):
            assert (journal.user_id, journal.api_key_id, journal.on_behalf_of_id) == (cast.alex.id, None, None)

    async def test_a_person_s_own_key(self, db_session, cast):
        key, agent_session_id = await _key(db_session, cast.alex)
        with _through(cast.alex, key, agent_session_id):
            relation = await _relations.create(db_session, cast.a, cast.b, "relates", actor=cast.alex)
        await db_session.commit()
        await db_session.refresh(relation)
        assert relation.origin == "agent"
        assert relation.created_by_id == cast.alex.id
        assert relation.created_via_api_key_id == key.id
        assert relation.created_agent_session_id == agent_session_id
        assert relation.created_on_behalf_of_id == cast.alex.id
        # Relation history records the key and the person from now on.
        journals = await _relation_journals(db_session, cast.a, cast.b)
        assert len(journals) == 2
        for journal in journals:
            assert (journal.api_key_id, journal.on_behalf_of_id) == (key.id, cast.alex.id)

    async def test_a_service_account_for_alex_keeps_alex_after_works_for_changes(self, db_session, cast):
        key, agent_session_id = await _key(db_session, cast.bot)
        with _through(cast.bot, key, agent_session_id):
            relation = await _relations.create(db_session, cast.a, cast.b, "precedes", actor=cast.bot)
        await db_session.commit()
        relation_id = relation.id

        cast.bot.works_for_id = cast.priya.id
        await db_session.commit()
        stmt = select(IssueRelation).where(IssueRelation.id == relation_id)
        stored = (await db_session.execute(stmt.execution_options(populate_existing=True))).scalar_one()
        assert (stored.origin, stored.created_by_id, stored.created_on_behalf_of_id) == (
            "agent",
            cast.bot.id,
            cast.alex.id,
        )
        assert stored.created_autonomous is False
        for journal in await _relation_journals(db_session, cast.a, cast.b):
            assert (journal.user_id, journal.on_behalf_of_id) == (cast.bot.id, cast.alex.id)

    async def test_nothing_proves_who_acted_outside_a_request(self, db_session, cast):
        """A write with no principal and nobody signed in (a task or command that set none) is ``unknown``."""
        relation = await _relations.create(db_session, cast.a, cast.b, "blocks", actor=cast.alex)
        await db_session.commit()
        await db_session.refresh(relation)
        assert (relation.origin, relation.created_by_id, relation.created_via_api_key_id) == ("unknown", None, None)
        assert (relation.created_on_behalf_of_id, relation.created_autonomous) == (None, False)
        assert describe(relation)["acting"] == "unknown"
        # The history entries still name the user the code passed: that is what history records.
        journals = await _relation_journals(db_session, cast.a, cast.b)
        assert [journal.user_id for journal in journals] == [cast.alex.id, cast.alex.id]

    async def test_autonomous_and_unknown_are_told_apart(self, db_session, cast):
        key, agent_session_id = await _key(db_session, cast.loner)
        with _through(cast.loner, key, agent_session_id):
            autonomous = await _relations.create(db_session, cast.a, cast.b, "relates", actor=cast.loner)
        legacy = IssueRelation(issue_from_id=cast.b.id, issue_to_id=cast.a.id, relation_type="blocks")
        db_session.add(legacy)
        await db_session.commit()
        await db_session.refresh(autonomous)
        await db_session.refresh(legacy)

        assert (autonomous.origin, autonomous.created_autonomous, autonomous.created_on_behalf_of_id) == (
            "agent",
            True,
            None,
        )
        assert (legacy.origin, legacy.created_autonomous, legacy.created_on_behalf_of_id) == ("unknown", False, None)
        assert describe(autonomous)["acting"] == "autonomous"
        assert describe(legacy)["acting"] == "unknown"


class TestOnBehalfOfGuard:
    async def _audit(self, db: AsyncSession, bot_id: int) -> list[SecurityAuditLog]:
        """The refusals of *bot_id* only: other workers write the same event type for their own bots."""
        rows = await db.execute(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == bot_id
            )
        )
        return list(rows.scalars())

    async def test_an_item_the_person_may_not_see_is_refused_and_not_named(self, db_session, cast):
        key, agent_session_id = await _key(db_session, cast.bot)
        secret_key, secret_subject = cast.secret.display_key, cast.secret.subject
        bot_id, alex_id, secret_id = cast.bot.id, cast.alex.id, cast.secret.id
        with _through(cast.bot, key, agent_session_id), pytest.raises(OnBehalfOfError) as refused:
            await _relations.create(db_session, cast.a, cast.secret, "relates", actor=cast.bot)
        assert refused.value.code == "on_behalf_of_not_permitted"
        assert refused.value.status_code == 403
        assert secret_key not in refused.value.message
        await db_session.rollback()

        count = await db_session.scalar(select(func.count()).select_from(IssueRelation))
        assert count == 0
        [row] = await self._audit(db_session, bot_id)
        assert row.user_id == bot_id
        assert row.permission == "manage_issue_relations"
        assert row.details["reason"] == "on_behalf_of_not_permitted"
        assert row.details["on_behalf_of"] == alex_id
        text = repr(row.details) + repr(row.resource_id) + repr(row.resource_type)
        assert secret_key not in text and secret_subject not in text
        assert not re.search(rf"(?<!\d){secret_id}(?!\d)", text)

    async def test_the_same_change_through_the_bot_s_own_permissions_alone_would_pass(self, db_session, cast):
        """Control for the test above: the bot may see and link the private issue itself."""
        key, agent_session_id = await _key(db_session, cast.loner)
        cast.secret.assigned_to_id = cast.loner.id
        await db_session.commit()
        with _through(cast.loner, key, agent_session_id):
            relation = await _relations.create(db_session, cast.a, cast.secret, "relates", actor=cast.loner)
        assert relation.id is not None

    async def test_a_person_without_the_permission(self, db_session, cast):
        cast.bot.works_for_id = cast.priya.id
        await db_session.commit()
        key, agent_session_id = await _key(db_session, cast.bot)
        with _through(cast.bot, key, agent_session_id), pytest.raises(OnBehalfOfError) as refused:
            await _relations.create(db_session, cast.a, cast.b, "relates", actor=cast.bot)
        assert refused.value.code == "on_behalf_of_not_permitted"

    async def test_an_inactive_person(self, db_session, cast):
        cast.alex.status = "deactivated"
        await db_session.commit()
        key, agent_session_id = await _key(db_session, cast.bot)
        bot_id = cast.bot.id
        with _through(cast.bot, key, agent_session_id), pytest.raises(OnBehalfOfError) as refused:
            await _relations.create(db_session, cast.a, cast.b, "relates", actor=cast.bot)
        assert refused.value.code == "on_behalf_of_inactive"
        assert [row.details["reason"] for row in await self._audit(db_session, bot_id)] == ["on_behalf_of_inactive"]

    async def test_deleting_is_guarded_too(self, db_session, cast):
        relation = await _relations.create(db_session, cast.a, cast.b, "relates", actor=cast.alex)
        await db_session.commit()
        relation_id = relation.id
        cast.bot.works_for_id = cast.priya.id
        await db_session.commit()
        key, agent_session_id = await _key(db_session, cast.bot)
        with _through(cast.bot, key, agent_session_id), pytest.raises(OnBehalfOfError):
            await _relations.delete(db_session, relation_id, cast.bot)
        await db_session.rollback()
        assert await db_session.get(IssueRelation, relation_id) is not None


async def _suggest(db: AsyncSession, first: Issue | WikiPage, second: Issue | WikiPage) -> EntitySuggestion:
    model = await default_model(db, "lpv-model")
    source, target = pair_key(item_key(first), item_key(second))
    project_id, _ = await item_info(db, source)
    target_project_id, _ = await item_info(db, target)
    row = EntitySuggestion(
        project_id=project_id,
        target_project_id=target_project_id,
        model_id=model.id,
        method=METHOD_EMBEDDING,
        score=0.9,
        **{f"source_{source[0]}_id": source[1], f"target_{target[0]}_id": target[1]},
    )
    db.add(row)
    await db.commit()
    return row


class TestAcceptedSuggestions:
    async def test_a_hand_link_closes_the_suggestion_and_a_later_one_is_link_exists(self, db_session, cast):
        from specivo.core.exceptions import ValidationError
        from specivo.services.typed_link_service import LinkExistsError, add_typed_link

        handbook = await page(db_session, cast.world, cast.world.home, "Pairing handbook")
        suggestion = await _suggest(db_session, cast.a, handbook)
        page_end, issue_end = ("wiki_page", handbook.id), ("issue", cast.a.id)
        with acting_principal.signed_in(cast.alex.id):
            await add_typed_link(db_session, cast.alex, page_end, issue_end, "documents")
            await db_session.commit()
            await db_session.refresh(suggestion)
            assert suggestion.status == "accepted"
            with pytest.raises(ValidationError, match="already accepted"):
                await decide(db_session, cast.alex, "accept", page_end, issue_end, link_type="see_also")
            await db_session.rollback()
            # An open suggestion for a pair already linked by hand is refused as link_exists.
            for row in (cast.alex, suggestion):
                await db_session.refresh(row)
            suggestion.status = "suggested"
            await db_session.commit()
            with pytest.raises(LinkExistsError) as exc:
                await decide(db_session, cast.alex, "accept", page_end, issue_end, link_type="see_also")
        assert exc.value.code == "link_exists"
        assert exc.value.link_type == "documents"

    async def test_a_relation_accepted_in_the_browser_is_confirmed_by_the_person(self, db_session, cast):
        await _suggest(db_session, cast.a, cast.b)
        with acting_principal.signed_in(cast.alex.id):
            decision = await decide(db_session, cast.alex, "accept", ("issue", cast.a.id), ("issue", cast.b.id))
        await db_session.commit()
        relation = await db_session.get(IssueRelation, decision.relation_id)
        await db_session.refresh(relation)
        assert (relation.origin, relation.origin_detail) == ("similarity", "lpv-model-32")
        assert relation.confirmed_by_id == cast.alex.id
        assert relation.confirmed_at is not None
        assert relation.confirmed_via_api_key_id is None
        assert describe(relation)["confirmation"] == "confirmed"

    async def test_an_accept_outside_a_request_does_not_claim_a_browser(self, db_session, cast):
        await _suggest(db_session, cast.a, cast.b)
        decision = await decide(db_session, cast.alex, "accept", ("issue", cast.a.id), ("issue", cast.b.id))
        await db_session.commit()
        relation = await db_session.get(IssueRelation, decision.relation_id)
        await db_session.refresh(relation)
        assert (relation.confirmed_by_id, relation.confirmed_channel_unknown) == (cast.alex.id, True)
        assert describe(relation)["confirmation"] == "confirmed_channel_unknown"

    async def test_a_typed_link_accepted_through_a_key_is_agent_confirmed(self, db_session, cast):
        handbook = await page(db_session, cast.world, cast.world.home, "Harbour handbook")
        suggestion = await _suggest(db_session, cast.a, handbook)
        key, agent_session_id = await _key(db_session, cast.bot)
        with _through(cast.bot, key, agent_session_id):
            await decide(
                db_session, cast.bot, "accept", ("wiki_page", handbook.id), ("issue", cast.a.id), link_type="documents"
            )
        await db_session.commit()
        link = (await db_session.execute(select(EntityLink).where(EntityLink.kind == KIND_TYPED_LINK))).scalar_one()
        assert (link.origin, link.origin_detail) == ("similarity", "lpv-model-32")
        assert (link.confirmed_by_id, link.confirmed_via_api_key_id, link.confirmed_on_behalf_of_id) == (
            cast.bot.id,
            key.id,
            cast.alex.id,
        )
        # Accepted by an agent on behalf of Alex: not "confirmed by a person".
        assert describe(link)["confirmation"] == "agent_confirmed"
        await db_session.refresh(suggestion)
        assert (suggestion.decided_by_id, suggestion.decided_via_api_key_id, suggestion.decided_on_behalf_of_id) == (
            cast.bot.id,
            key.id,
            cast.alex.id,
        )

    async def test_a_suggestion_the_person_may_not_decide_is_refused(self, db_session, cast):
        await _suggest(db_session, cast.a, cast.b)
        cast.bot.works_for_id = cast.priya.id
        await db_session.commit()
        key, agent_session_id = await _key(db_session, cast.bot)
        with _through(cast.bot, key, agent_session_id), pytest.raises(OnBehalfOfError):
            await decide(db_session, cast.bot, "dismiss", ("issue", cast.a.id), ("issue", cast.b.id))


@dataclass
class CrossProject:
    cast: Cast
    persons: dict[str, User]  # "source", "target", "both": where each may link
    x: Issue  # in the other project, visible to all of them


@pytest.fixture
async def cross(db_session: AsyncSession, cast: Cast) -> CrossProject:
    """A second project: the bot may link in both, each person in the projects their name says."""
    other = ProjectFactory.build(
        key="LPVO", name="LPV Other", is_public=False, settings={METHOD_SETTING: METHOD_EMBEDDING, SETTING: True}
    )
    cast.world.home.settings = {**cast.world.home.settings, SETTING: True}
    await set_instance_opt_in(db_session, True, cast.world.admin)
    db_session.add(other)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=other.id, name="issue_tracking"))
    await db_session.commit()
    await grant(db_session, cast.bot, other, _RELATING)
    persons: dict[str, User] = {}
    for name in ("source", "target", "both"):
        person = UserFactory.build(login=f"lpv_x_{name}", status="active")
        db_session.add(person)
        await db_session.commit()
        home_perms = ["view_issues", "manage_issue_relations"] if name in ("source", "both") else ["view_issues"]
        other_perms = ["view_issues", "manage_issue_relations"] if name in ("target", "both") else ["view_issues"]
        await grant(db_session, person, cast.world.home, home_perms)
        await grant(db_session, person, other, other_perms)
        persons[name] = person
    x = await issue(db_session, cast.world, other, "Lighthouse rota across the bay")
    return CrossProject(cast, persons, x)


def _names(cross: CrossProject) -> dict:
    """What a refusal must not name, read before the refusal's rollback expires the rows."""
    return {
        "bot": cross.cast.bot.id,
        "projects": {cross.cast.world.home.id, cross.x.project_id},
        "items": [(str(i.id), i.display_key, i.subject) for i in (cross.cast.a, cross.x)],
    }


async def _refusal_names_nothing(db: AsyncSession, names: dict) -> None:
    """One audit row: the bot, the reason, the project refused in; no item named anywhere in it."""
    [row] = (
        await db.execute(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == names["bot"]
            )
        )
    ).scalars()
    assert (row.user_id, row.details["reason"], row.permission) == (
        names["bot"],
        "on_behalf_of_not_permitted",
        "manage_issue_relations",
    )
    assert row.project_id in names["projects"]
    assert row.resource_id is None and row.resource_type is None
    text = repr(row.details)
    for item_id, key, subject in names["items"]:
        # A whole-number match: id 68 must not trip over an unrelated id 168.
        assert not re.search(rf"(?<!\d){item_id}(?!\d)", text) and key not in text and subject not in text


async def _bot_for(db: AsyncSession, cross: CrossProject, person: str) -> tuple[ApiKey, int]:
    cross.cast.bot.works_for_id = cross.persons[person].id
    await db.commit()
    return await _key(db, cross.cast.bot)


class TestCrossProjectOnBehalfOf:
    """The person a service account works for needs the permission in the project of each item."""

    @pytest.mark.parametrize("person", ["source", "target"])
    async def test_a_relation_is_refused_unless_the_person_may_link_in_both_projects(self, db_session, cross, person):
        key, agent_session_id = await _bot_for(db_session, cross, person)
        names = _names(cross)
        with _through(cross.cast.bot, key, agent_session_id), pytest.raises(OnBehalfOfError) as refused:
            await _relations.create(db_session, cross.cast.a, cross.x, "relates", actor=cross.cast.bot)
        assert refused.value.code == "on_behalf_of_not_permitted"
        await db_session.rollback()
        assert await db_session.scalar(select(func.count()).select_from(IssueRelation)) == 0
        await _refusal_names_nothing(db_session, names)

    @pytest.mark.parametrize("person", ["source", "target"])
    async def test_a_cross_project_suggestion_is_refused_unless_the_person_may_link_in_both(
        self, db_session, cross, person
    ):
        suggestion = await _suggest(db_session, cross.cast.a, cross.x)
        suggestion_id = suggestion.id
        key, agent_session_id = await _bot_for(db_session, cross, person)
        names = _names(cross)
        with _through(cross.cast.bot, key, agent_session_id), pytest.raises(OnBehalfOfError) as refused:
            await decide(db_session, cross.cast.bot, "accept", ("issue", cross.cast.a.id), ("issue", cross.x.id))
        assert refused.value.code == "on_behalf_of_not_permitted"
        await db_session.rollback()
        await _refusal_names_nothing(db_session, names)
        assert await db_session.scalar(select(func.count()).select_from(IssueRelation)) == 0
        stored = await db_session.get(EntitySuggestion, suggestion_id)
        assert stored is not None and stored.status == "suggested"

    async def test_a_person_who_may_link_in_both_projects_lets_both_through(self, db_session, cross):
        await _suggest(db_session, cross.cast.a, cross.x)
        key, agent_session_id = await _bot_for(db_session, cross, "both")
        with _through(cross.cast.bot, key, agent_session_id):
            accepted = await decide(
                db_session, cross.cast.bot, "accept", ("issue", cross.cast.a.id), ("issue", cross.x.id)
            )
            made = await _relations.create(db_session, cross.cast.b, cross.x, "blocks", actor=cross.cast.bot)
        await db_session.commit()
        relation = await db_session.get(IssueRelation, accepted.relation_id)
        assert relation is not None and relation.confirmed_on_behalf_of_id == cross.persons["both"].id
        assert made.created_on_behalf_of_id == cross.persons["both"].id
