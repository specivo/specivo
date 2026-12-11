"""The world of the graph visibility sweep: a private issue, a hidden project and a project with issue tracking off.

Not a test module. Built on ``glossary_world`` (project ``<P>`` with a public and a private issue,
``<P>B``, and ``<P>H`` that only ``manager`` belongs to), then filled so that every graph read has
something private to leak:

- In ``<P>``: public issue ``open`` (related to the private issue ``secret``, to the hidden project's
  issue and to a public follow-up that only the private issue connects to ``open``'s neighbourhood), a
  page ``design-notes``, the glossary concept "Ledger" (alias "tally") whose rule mentions are found in
  the private and hidden texts too, decisions sourced from the private issue and linked to the hidden one,
  people edges on, comments by ``manager``.
- In ``<P>H``: an issue and a page, both about the ledger, and a decision linked to ``open`` and the page.
- In ``<P>B`` (the module project): issue ``other``, a page, a concept, a decision sourced from the issue
  and linked to the page, people edges on. Its readers are ``scoped``; ``set_issue_tracking`` switches the module.

Readers: ``manager`` (the first member: sees everything) and ``recorder`` (the second: not the private
issue and nothing of ``<P>H``). ``NEEDLES`` are the strings that must never reach ``recorder``;
``MODULE_NEEDLES`` those that must never reach anyone once issue tracking is off in ``<P>B``.
No AI provider and no embedding model is configured: nothing here can call one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import EnabledModule
from specivo.models.relation import IssueRelation
from specivo.models.role import Role
from specivo.schemas.glossary import GlossaryConceptCreate
from specivo.services.entity_link_people import PEOPLE_EDGES_SETTING
from specivo.services.glossary_rematch import rematch_project
from specivo.services.glossary_service import GlossaryService
from specivo.services.journal_service import JournalService
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from tests.integration.decision_world import call, record
from tests.integration.glossary_world import World, build_glossary_world
from tests.integration.link_graph_helpers import rebuild

PRIVATE_TOKEN = "zebrafish"
HIDDEN_TOKEN = "quokka"
MODULE_TOKEN = "marmot"


@dataclass
class Sweep:
    world: World
    ids: dict[str, int] = field(default_factory=dict)
    refs: dict[str, str] = field(default_factory=dict)

    @property
    def p(self) -> str:
        return self.world.prefix

    @property
    def needles(self) -> list[re.Pattern[str]]:
        """What the second member must never see: the private issue and the hidden project's content."""
        w = self.world
        words = [PRIVATE_TOKEN, HIDDEN_TOKEN, w.refs["secret"], w.refs["hidden"], f"{w.prefix}H/quokka-runbook"]
        return [_needle(word) for word in words]

    @property
    def module_needles(self) -> list[re.Pattern[str]]:
        """What issue tracking switched off must hide in ``<P>B``: its issue's subject and key."""
        return [_needle(MODULE_TOKEN), _needle(self.world.refs["other"])]


def _needle(word: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![0-9])", re.IGNORECASE)


def found(body: str, needles: list[re.Pattern[str]]) -> list[str]:
    """The needles that occur in *body* (empty when nothing leaked)."""
    return [n.pattern for n in needles if n.search(body)]


async def build_sweep(db: AsyncSession, client: AsyncClient, prefix: str) -> Sweep:
    world = await build_glossary_world(db, prefix)
    sweep = Sweep(world)
    issues = world.issues
    manager, recorder, scoped = world.user("manager"), world.user("recorder"), world.user("scoped")
    p, other, hidden = world.project, world.other, world.hidden

    issues["open"].subject = "Pick the database"
    issues["open"].description = "Compare the ledger options."
    issues["secret"].subject = f"{PRIVATE_TOKEN.title()} ledger audit"
    issues[
        "secret"
    ].description = f"The {PRIVATE_TOKEN} ledger holds vendor terms. See {issues['open'].project_key}-1 and {issues['open'].project_key}-99 (broken)."  # noqa: E501
    issues["secret"].assigned_to_id = manager.id
    issues["hidden"].subject = f"{HIDDEN_TOKEN.title()} ledger plan"
    issues["hidden"].description = f"The {HIDDEN_TOKEN} ledger plan. See {world.refs['open']}."
    issues["other"].subject = f"{MODULE_TOKEN.title()} ledger review"
    issues["other"].description = f"The {MODULE_TOKEN} ledger needs a review, see {other.key}-99 (broken)."
    issues["other"].assigned_to_id = scoped.id
    for project in (p, other):
        project.settings = {**(project.settings or {}), PEOPLE_EDGES_SETTING: ["author", "commenter", "wiki_editor"]}

    wiki = WikiService()
    follow_up = await _follow_up(db, world)
    notes, _content = await wiki.get_page(db, p.id, "design-notes")
    hidden_page, _ = await wiki.create_page(
        db, hidden.id, "Quokka runbook", f"The {HIDDEN_TOKEN} ledger runbook.", manager
    )
    opal, _ = await wiki.create_page(db, other.id, "Opal notes", "Notes about the ledger rules.", scoped)
    await _let_curators_link(db, world)
    await db.commit()
    sweep.ids.update(follow_up=follow_up.id, hidden_page=hidden_page.id, opal=opal.id, notes=notes.id)
    sweep.refs.update(follow_up=follow_up.display_key, opal=f"wiki:{other.key}/{opal.slug}", notes=world.page_ref)

    for source, target in (("open", "secret"), ("open", "hidden"), ("secret", "follow_up")):
        target_issue = follow_up if target == "follow_up" else issues[target]
        db.add(
            IssueRelation(
                issue_from_id=issues[source].id, issue_to_id=target_issue.id, relation_type="relates", origin="person"
            )
        )
    db.add(
        IssueRelation(
            issue_from_id=issues["open"].id, issue_to_id=issues["other"].id, relation_type="relates", origin="person"
        )
    )
    await db.commit()

    journals = JournalService()
    await journals.add_comment(db, issues["secret"], manager, f"A {PRIVATE_TOKEN} note")
    await journals.add_comment(db, issues["other"], scoped, f"A {MODULE_TOKEN} note")
    await db.commit()

    for project, who in ((p, "recorder"), (other, "scoped")):
        await GlossaryService().create(
            db, project, GlossaryConceptCreate(name="Ledger", aliases=["tally"]), world.user(who)
        )
    await db.commit()
    await rematch_project(db, p.id)
    await rematch_project(db, other.id)

    await _decisions(db, client, world, sweep.refs["opal"])
    clear_role_cache(db)
    for who, source, target, kind in (
        ("manager", sweep.refs["notes"], world.refs["secret"], "documents"),
        ("manager", world.refs["hidden"], sweep.refs["notes"], "see_also"),
        ("scoped", sweep.refs["opal"], world.refs["other"], "documents"),
    ):
        resp = await call(
            client, world, who, "POST", "/api/v1/links/", json={"source": source, "target": target, "link_type": kind}
        )
        assert resp.status_code == 201, resp.text
    await rebuild(db, *issues.values(), follow_up)
    clear_role_cache(db)
    return sweep


async def _let_curators_link(db: AsyncSession, world: World) -> None:
    """Typed links need ``edit_issues`` or ``manage_wiki``: add them to the Curator role the readers share."""
    role = (await db.execute(select(Role).where(Role.name == f"{world.prefix} Curator"))).scalar_one()
    role.permissions = sorted({*role.permissions, "edit_issues", "manage_wiki"})
    await db.flush()


async def _follow_up(db: AsyncSession, world: World):
    from tests.integration.decision_world import _issue  # the world's own issue factory

    project = world.project
    donor = world.issues["open"]
    made = await _issue(
        db,
        project,
        3,
        world.user("manager"),
        (donor.tracker_id, donor.status_id, donor.priority_id),
        subject="Public follow-up",
    )
    project.issue_sequence = 3
    await db.flush()
    return made


async def _decisions(db: AsyncSession, client: AsyncClient, world: World, opal_ref: str) -> None:
    await record(client, world, "manager", title="Keep one ledger", statement="One ledger.", source=world.refs["open"])
    sourced = await record(
        client, world, "manager", title="Ledger retention", statement="Keep it.", source=world.refs["secret"]
    )
    resp = await call(
        client,
        world,
        "manager",
        "POST",
        f"{world.base}{sourced['number']}/links/",
        json={"target": world.refs["hidden"], "link_type": "relates"},
    )
    assert resp.status_code == 201, resp.text
    # A decision of the hidden project linked to the public issue and page: their "Decisions" blocks list it
    # for ``manager`` only.
    hidden_base = f"/api/v1/projects/{world.hidden.key}/decisions/"
    resp = await call(
        client,
        world,
        "manager",
        "POST",
        hidden_base,
        json={"title": f"{HIDDEN_TOKEN.title()} retention", "statement": "Keep it."},
    )
    assert resp.status_code == 201, resp.text
    hidden_number = resp.json()["number"]
    for target in (world.refs["open"], world.page_ref):
        resp = await call(
            client,
            world,
            "manager",
            "POST",
            f"{hidden_base}{hidden_number}/links/",
            json={"target": target, "link_type": "relates"},
        )
        assert resp.status_code == 201, resp.text
    other_base = f"/api/v1/projects/{world.other.key}/decisions/"
    resp = await call(
        client,
        world,
        "scoped",
        "POST",
        other_base,
        json={"title": "Ledger rule", "statement": "Review it.", "source": world.refs["other"]},
    )
    assert resp.status_code == 201, resp.text
    # Also linked to the module project's page: its "Decisions" block keeps it with issue tracking off.
    resp = await call(
        client,
        world,
        "scoped",
        "POST",
        f"{other_base}{resp.json()['number']}/links/",
        json={"target": opal_ref, "link_type": "relates"},
    )
    assert resp.status_code == 201, resp.text


async def set_issue_tracking(db: AsyncSession, sweep: Sweep, enabled: bool) -> None:
    """Switch the issue tracking module of ``<P>B`` and forget what the role cache knows."""
    project_id = sweep.world.other.id
    await db.execute(
        delete(EnabledModule).where(EnabledModule.project_id == project_id, EnabledModule.name == "issue_tracking")
    )
    if enabled:
        db.add(EnabledModule(project_id=project_id, name="issue_tracking"))
    await db.commit()
    clear_role_cache(db)


async def concept_id(client: AsyncClient, sweep: Sweep, who: str, key: str) -> int:
    resp = await call(client, sweep.world, who, "GET", f"/api/v1/projects/{key}/glossary/", params={"q": "ledger"})
    assert resp.status_code == 200, resp.text
    return int(resp.json()["items"][0]["id"])


__all__ = ["Sweep", "build_sweep", "concept_id", "found", "set_issue_tracking"]
