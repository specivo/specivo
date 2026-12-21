"""The world of the link graph read equivalence test: every kind of edge, and something hidden behind each.

Not a test module. Built on ``link_graph_helpers.build_world`` (``<P>H``, private, and ``<P>X``, which no
one but the admin reads), then filled so that the batched neighbour reads, the path search, the project
graph and the link suggestions all meet content a reader may not see:

- In ``<P>H``: ``hub``, mentioned by six issues (``m3`` private, ``m5`` through a public comment,
  ``m6`` through a private one), so a small limit caps the inbound text links; ``root``, which links
  to a page, a missing page, a trashed page, the private issue, issues and pages of the other projects,
  carries tags, a version, an assignee, files (on the issue, the page and a private comment), commits and
  pull requests, three children (one private), relations (one to a private issue) and similar-item
  suggestions (one between two items that are linked already, one of root to itself), and hand-typed
  commit SHAs (one naming its linked commit; ``m1``, two hops from the hub, names the private one).
- Older history, so the time windows decide: ``root``, ``c1``, ``hub`` and ``m1`` created weeks ago,
  ``c1`` moved under ``root`` (a journal) two hours ago, root's link to the hub and its relation to
  ``m1`` ten days old.
- ``<P>X``: a hidden issue that mentions ``hub``, and a page.
- ``<P>P``: a public project the outsider (no membership) reads through the Non member role; its
  issues mention ``root`` and each other.
- ``<P>M``: the wiki module off; ``<P>T``: issue tracking off. ``root`` links into both.
- A glossary concept with rule mentions in ``<P>H`` (in the private issue too).

Readers: ``admin``, ``manager`` (assigned the private issue, so sees it), ``reader`` (default
visibility), ``viewer`` (sees only its own issues), ``outsider`` (a non-member of every project), and
two project-limited API keys (an admin's limited to ``<P>H``, the reader's limited to ``<P>P``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.attachment import Attachment
from specivo.models.concept import ConceptMention, EntityConcept
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import JournalDetail
from specivo.models.link_suggestion import EntitySuggestion
from specivo.models.project import EnabledModule, Project
from specivo.models.relation import IssueRelation
from specivo.models.repository import IssueCommitLink, IssuePullRequestLink, PullRequest, RepositoryCommit
from specivo.models.role import Role
from specivo.models.tag import Tag, TagLink
from specivo.models.user import User
from specivo.models.version import Version
from specivo.models.wiki import WikiPage
from specivo.schemas.glossary import GlossaryConceptCreate
from specivo.services.entity_link_nodes import COMMITS_KEY
from specivo.services.glossary_rematch import rematch_project
from specivo.services.glossary_service import GlossaryService
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.fixtures.forge_hooks import make_integration
from tests.integration.link_graph_helpers import World, build_world, comment, grant, issue, page, rebuild
from tests.integration.link_suggestion_helpers import default_model, embed

READ = ["view_issues", "view_wiki", "add_issue_notes"]


@dataclass
class ReadsWorld:
    base: World
    users: dict[str, User] = field(default_factory=dict)
    projects: dict[str, Project] = field(default_factory=dict)
    issues: dict[str, Issue] = field(default_factory=dict)
    pages: dict[str, WikiPage] = field(default_factory=dict)
    ids: dict[str, int] = field(default_factory=dict)


async def _project(db: AsyncSession, key: str, *, public: bool, modules: tuple[str, ...]) -> Project:
    project = ProjectFactory.build(key=key, name=f"{key} project", is_public=public)
    db.add(project)
    await db.flush()
    for name in modules:
        db.add(EnabledModule(project_id=project.id, name=name))
    await db.commit()
    return project


async def _role(db: AsyncSession, user: User, project: Project, visibility: str) -> None:
    """A member of *project* with the reading permissions and *visibility* (``all``, ``default``, ``own``)."""
    await grant(db, user, project, READ)
    role = (await db.execute(select(Role).where(Role.name == f"role-{project.key}-{user.login}"))).scalar_one()
    role.issues_visibility = visibility
    await db.commit()
    clear_role_cache(db)


async def _file(db: AsyncSession, world: World, container_type: str, container_id: int, name: str) -> Attachment:
    attachment = Attachment(
        container_type=container_type,
        container_id=container_id,
        filename=name,
        disk_filename=f"lre-{name}",
        filesize=1,
        author_id=world.admin.id,
    )
    db.add(attachment)
    await db.flush()
    return attachment


async def build_reads_world(db: AsyncSession, prefix: str) -> ReadsWorld:
    base = await build_world(db, prefix)
    rw = ReadsWorld(base)
    home, hidden = base.home, base.hidden
    pub = await _project(db, f"{prefix}P", public=True, modules=("issue_tracking", "wiki"))
    mod = await _project(db, f"{prefix}M", public=False, modules=("issue_tracking",))
    trk = await _project(db, f"{prefix}T", public=False, modules=("wiki",))
    rw.projects = {"home": home, "hidden": hidden, "pub": pub, "mod": mod, "trk": trk}

    low = prefix.lower()
    manager = UserFactory.build(login=f"{low}_manager", status="active")
    viewer = UserFactory.build(login=f"{low}_viewer", status="active")
    outsider = UserFactory.build(login=f"{low}_outsider", status="active")
    db.add_all([manager, viewer, outsider])
    await db.flush()
    await _role(db, manager, home, "all")
    await _role(db, viewer, home, "own")
    for project in (mod, trk):
        await grant(db, base.reader, project, READ)
        await grant(db, manager, project, READ)
    rw.users = {"admin": base.admin, "manager": manager, "reader": base.reader, "viewer": viewer, "outsider": outsider}

    # Content the links point at first, so every reference resolves when the sources are rebuilt.
    i = rw.issues
    p = rw.pages
    i["hub"] = await issue(db, base, home, "Hub")
    i["secret"] = await issue(db, base, home, "Secret plan", private=True)
    i["x1"] = await issue(db, base, hidden, "Hidden work")
    p["xpage"] = await page(db, base, hidden, "Hidden Page")
    i["m_issue"] = await issue(db, base, mod, "Module issue")
    p["m_page"] = await page(db, base, mod, "Module Page")
    i["t_issue"] = await issue(db, base, trk, "Tracking off issue")
    p["t_page"] = await page(db, base, trk, "Tracking Page")
    p["trashed"] = await page(db, base, home, "Trashed Page")
    i["p1"] = await issue(db, base, pub, "Public one")
    i["root"] = await issue(
        db,
        base,
        home,
        "Root",
        f"See [[Design Notes]], [[Missing Page]] and [[Trashed Page]]; {i['hub'].display_key}, "
        f"{i['secret'].display_key}, {i['x1'].display_key}, {i['m_issue'].display_key}, "
        f"{i['t_issue'].display_key}, {i['p1'].display_key}, [[{mod.key}:Module Page]], "
        f"[[{trk.key}:Tracking Page]], [[{hidden.key}:Hidden Page]] and {home.key}-999. "
        "A ledger. ![chart](chart.png)",
    )
    p["notes"] = await page(
        db,
        base,
        home,
        "Design Notes",
        f"Background in {i['hub'].display_key}, [[Trashed Page]] and {i['root'].display_key}",
    )
    for name, private in (("m1", False), ("m2", False), ("m3", True), ("m4", False)):
        text = f"About {i['hub'].display_key} and a ledger"
        i[name] = await issue(db, base, home, f"Mention {name}", text, private=private)
    i["m5"] = await issue(db, base, home, "Mention m5")
    i["m6"] = await issue(db, base, home, "Mention m6")
    i["x2"] = await issue(db, base, hidden, "Hidden mention", f"Also {i['hub'].display_key}")
    i["p2"] = await issue(db, base, pub, "Public two", f"Follows {i['p1'].display_key} and {i['root'].display_key}")
    i["p3"] = await issue(db, base, pub, "Public three", f"After {i['p2'].display_key}")
    for name, private in (("c1", False), ("c2", True), ("c3", False)):
        i[name] = await issue(db, base, home, f"Child {name}", f"Part of {i['root'].display_key}", private=private)
        i[name].parent_id = i["root"].id
    i["c3"].assigned_to_id = viewer.id
    # A private issue is seen by its assignee (and admins): the manager's.
    i["secret"].assigned_to_id = manager.id
    i["root"].assigned_to_id = viewer.id
    i["secret"].description = f"Shortcut to {i['hub'].display_key}; a ledger"
    await db.commit()
    p["sub"] = await page(db, base, home, "Sub Notes", f"Under the notes, see {i['m4'].display_key}")
    p["sub"].parent_id = p["notes"].id
    await db.commit()

    public_note = await comment(db, base, i["m5"], f"Relates to {i['hub'].display_key}")
    private_note = await comment(db, base, i["m6"], f"Privately {i['hub'].display_key} ![n](numbers.png)", private=True)
    root_note = await comment(db, base, i["root"], f"Later: [[Design Notes]] and {i['m1'].display_key}")
    await db.commit()

    # Relations, tags, a version, files, commits and pull requests.
    db.add_all(
        [
            IssueRelation(issue_from_id=i["root"].id, issue_to_id=i["m1"].id, relation_type="blocks"),
            IssueRelation(issue_from_id=i["m2"].id, issue_to_id=i["root"].id, relation_type="relates"),
            IssueRelation(issue_from_id=i["secret"].id, issue_to_id=i["root"].id, relation_type="relates"),
            IssueRelation(issue_from_id=i["hub"].id, issue_to_id=i["c1"].id, relation_type="precedes"),
        ]
    )
    tags = [Tag(project_id=home.id, name=n) for n in ("rollout", "design", "ops")]
    db.add_all(tags)
    version = Version(project_id=home.id, name="v1")
    db.add(version)
    await db.flush()
    for tag, item in ((tags[2], i["root"]), (tags[0], i["root"]), (tags[1], i["root"]), (tags[0], i["secret"])):
        db.add(TagLink(tag_id=tag.id, issue_id=item.id))
    for tag in (tags[2], tags[1]):
        db.add(TagLink(tag_id=tag.id, wiki_page_id=p["notes"].id))
    for name in ("root", "m1", "secret"):
        i[name].fixed_version_id = version.id
    files = {
        "chart": await _file(db, base, "Issue", i["root"].id, "chart.png"),
        "sketch": await _file(db, base, "WikiPage", p["notes"].id, "sketch.png"),
        "numbers": await _file(db, base, "Journal", private_note.id, "numbers.png"),
    }
    integration = await make_integration(db, home)
    commits = [
        RepositoryCommit(integration_id=integration.id, sha="c0ffee00" + "1" * 32, message="Public"),
        RepositoryCommit(integration_id=integration.id, sha="deadbeef" + "2" * 32, message="Private"),
    ]
    prs = [
        PullRequest(integration_id=integration.id, provider="github", number=7, title="Open", state="open"),
        PullRequest(integration_id=integration.id, provider="github", number=8, title="Closed", state="closed"),
    ]
    db.add_all(commits + prs)
    await db.flush()
    db.add(IssueCommitLink(commit_id=commits[0].id, issue_id=i["root"].id, source="message"))
    db.add(IssueCommitLink(commit_id=commits[1].id, issue_id=i["secret"].id, source="message"))
    db.add(IssuePullRequestLink(pull_request_id=prs[0].id, issue_id=i["root"].id, source="branch"))
    db.add(IssuePullRequestLink(pull_request_id=prs[1].id, issue_id=i["secret"].id, source="branch"))
    # Hand-typed SHAs: root's first names the commit it is linked to already, m1 (two hops from the
    # hub) names the private one, and one names no commit at all.
    i["root"].issue_metadata = {COMMITS_KEY: ["c0ffee001111", "abcdef1234567"]}
    i["m1"].issue_metadata = {COMMITS_KEY: ["deadbeef2222", "c0ffee00"]}
    await db.commit()

    # Similar-item suggestions of the default model: one to a private issue, one between linked items,
    # one of root to itself.
    model = await default_model(db, f"{low}-model")
    await embed(db, model, i["root"], [1.0, 0.0, 0.0, 0.0])
    for other, score, kind in (
        (i["m4"], 0.91, "issue"),
        (i["secret"], 0.88, "issue"),
        (i["hub"], 0.87, "issue"),
        (p["notes"], 0.86, "page"),
        (i["c3"], 0.80, "issue"),
        (i["root"], 0.50, "issue"),
    ):
        db.add(
            EntitySuggestion(
                project_id=home.id,
                model_id=model.id,
                source_issue_id=i["root"].id,
                target_issue_id=other.id if kind == "issue" else None,
                target_wiki_page_id=other.id if kind == "page" else None,
                score=score,
            )
        )
    await db.commit()

    await WikiService().delete_page(db, p["trashed"].id, base.admin)
    await db.commit()

    await GlossaryService().create(db, home, GlossaryConceptCreate(name="Ledger", aliases=["tally"]), base.admin)
    await db.commit()

    await rebuild(
        db,
        *i.values(),
        *(pg for name, pg in p.items() if name != "trashed"),
        public_note,
        private_note,
        root_note,
    )
    # Creating the concept also queues an eager rematch, which skips the run when a Valkey lock of the
    # same project id is held (another xdist worker's project). Clear what it may have written, so one
    # run writes every mention, in the same order, every time.
    await db.execute(
        delete(ConceptMention).where(
            ConceptMention.concept_id.in_(select(EntityConcept.id).where(EntityConcept.project_id == home.id))
        )
    )
    await rematch_project(db, home.id)
    await db.commit()
    await _backdate(db, base, i)
    rw.ids = {
        "home": home.id,
        "pub": pub.id,
        "private_note": private_note.id,
        **{f"file_{name}": f.id for name, f in files.items()},
    }
    return rw


def node_of(rw: ReadsWorld, name: str) -> tuple[str, Any]:
    if name in rw.issues:
        return ("issue", rw.issues[name].id)
    return ("wiki_page", rw.pages[name].id)


def scoped(project_ids: list[int]) -> Any:
    """A project-limited API key's scope, for ``api_key_scope.bound_scope``."""
    from specivo.services.api_key_scope import ProjectScope

    return ProjectScope(frozenset(project_ids))


async def _backdate(db: AsyncSession, base: World, i: dict[str, Issue]) -> None:
    """Older history, so the windows decide: root, c1, the hub and m1 created weeks ago, c1 moved under
    root two hours ago, root's link to the hub and its relation to m1 written ten days ago."""
    now = datetime.now(UTC)
    for name in ("root", "c1", "hub", "m1"):
        i[name].created_at = now - timedelta(days=20)
    moved = await comment(db, base, i["c1"], "Moved under the root")
    moved.created_at = now - timedelta(hours=2)
    db.add(
        JournalDetail(
            journal_id=moved.id, property="attr", prop_key="parent_id", old_value=None, new_value=str(i["root"].id)
        )
    )
    await db.execute(
        update(EntityLink)
        .where(EntityLink.source_issue_id == i["root"].id, EntityLink.target_issue_id == i["hub"].id)
        .values(created_at=now - timedelta(days=10))
    )
    await db.execute(
        update(IssueRelation)
        .where(IssueRelation.issue_from_id == i["root"].id, IssueRelation.issue_to_id == i["m1"].id)
        .values(created_at=now - timedelta(days=10))
    )
    await db.commit()
