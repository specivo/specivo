"""The Context panel of the issue and wiki pages: a context pack, as the rows a person reads.

The panel shows what :func:`specivo.services.context_pack.build` returns for
the reader, in the same order and with the same items (the REST answer for the
same reader and budget), so nothing here ranks or filters. It adds only what a
page needs: the reason for each row in words ("documents this issue",
"blocks this issue"), the provenance label of the Links block
(:func:`specivo.services.link_provenance.describe_label`), the compact text for
"Copy as text", and whether the reader may accept or dismiss a suggestion.

Sections come in the pack's order. ``passages`` is left out: it stays empty
until meetings join the graph. ``suggested`` is there only at AI level 1.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import CONTEXT_PACK_MAX_BUDGET, CONTEXT_PACK_SECTION_MAX_ITEMS
from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services.entity_link_types import DECISION, ISSUE, WIKI_PAGE

#: The budget the panel opens with; "Show more" doubles it up to ``CONTEXT_PACK_MAX_BUDGET``.
PANEL_BUDGET = 4000
#: The sections the panel renders, in the pack's order (``passages`` is registered empty).
PANEL_SECTIONS = ("specs", "decisions", "issues", "glossary", "people", "suggested")
#: Sections of people and suggestions: neither counts as something linked.
_NOT_LINKS = frozenset({"people", "suggested"})


@dataclass(slots=True)
class PanelRow:
    ref: str
    shown_ref: str
    type: str
    title: str
    status: str | None
    url: str | None
    reason: str
    origin: str | None
    excerpt: str
    rank: int | None
    suggested: bool = False
    can_decide: bool = False
    both_issues: bool = False


@dataclass(slots=True)
class PanelSection:
    name: str
    rows: list[PanelRow]
    omitted: int
    # "Show more" can bring the omitted rows in: a bigger budget is left and the item cap is not reached.
    can_grow: bool = False


@dataclass(slots=True)
class Panel:
    root_ref: str
    root_type: str
    project: str
    budget: int
    next_budget: int | None
    sections: list[PanelSection] = field(default_factory=list)
    compact: str = ""
    truncated: bool = False
    # Empty panel only: whether the reader may add a link from this page (a relation, an edit of the page).
    can_add_link: bool = False

    @property
    def linked(self) -> int:
        """Rows of linked items: what the empty state counts (people and suggestions are not links)."""
        return sum(len(s.rows) for s in self.sections if s.name not in _NOT_LINKS)

    @property
    def total(self) -> int:
        return sum(len(s.rows) for s in self.sections)


async def build_panel(session: AsyncSession, user: User, ref: str, *, budget: int = PANEL_BUDGET) -> Panel:
    """The panel of *ref* for *user*; the pack's 404 for a ref the reader may not open, 422 for a bad budget."""
    from specivo.services import context_pack
    from specivo.services.context_pack_format import compact

    pack = await context_pack.build(session, user, ref, budget_tokens=budget)
    data = pack.as_dict()
    subject = data["subject"]
    next_budget = min(budget * 2, CONTEXT_PACK_MAX_BUDGET) if budget < CONTEXT_PACK_MAX_BUDGET else None
    panel = Panel(
        root_ref=subject["ref"],
        root_type=subject["type"],
        project=subject["project"] or "",
        budget=budget,
        next_budget=next_budget,
        compact=compact(data),
        truncated=bool(data["truncated"]),
    )
    allowed = await _decide_rights(session, user, data)
    for section in data["sections"]:
        if section["name"] not in PANEL_SECTIONS:
            continue
        rows = [_row(item, panel.root_type, allowed) for item in section["items"]]
        grows = next_budget is not None and len(rows) < CONTEXT_PACK_SECTION_MAX_ITEMS
        panel.sections.append(PanelSection(section["name"], rows, section["omitted"], grows and section["omitted"] > 0))
    if panel.linked == 0:
        panel.can_add_link = await _may_add_link(session, user, panel)
    return panel


async def _may_add_link(session: AsyncSession, user: User, panel: Panel) -> bool:
    """A relation for an issue (``manage_issue_relations``), an edit for a page (``manage_wiki``)."""
    from sqlalchemy import select

    from specivo.models.project import Project
    from specivo.services.permission_service import Permission, check_module_permission

    needed = {ISSUE: Permission.MANAGE_ISSUE_RELATIONS, WIKI_PAGE: Permission.MANAGE_WIKI}.get(panel.root_type)
    project_id = await session.scalar(select(Project.id).where(Project.key == panel.project))
    if needed is None or project_id is None:
        return False
    return await check_module_permission(session, user, project_id, needed)


async def _decide_rights(session: AsyncSession, user: User, data: dict[str, Any]) -> dict[str, bool]:
    """Whether *user* may accept or dismiss a suggestion to an issue and to a page; read only when there is one."""
    if not any(s["name"] == "suggested" and s["items"] for s in data["sections"]):
        return {}
    from specivo.services.context_pack import resolve_pack_root
    from specivo.services.link_suggestion_decisions import decide_permissions

    root = await resolve_pack_root(session, user, data["subject"]["ref"])
    if root[0] not in (ISSUE, WIKI_PAGE):
        return {}
    return await decide_permissions(session, user, root)


def _row(item: dict[str, Any], root_type: str, allowed: dict[str, bool]) -> PanelRow:
    from specivo.services.link_provenance import describe_label

    suggested = bool(item.get("suggested"))
    return PanelRow(
        ref=item["ref"],
        shown_ref=item["ref"].removeprefix("wiki:"),
        type=item["type"],
        title=item["title"],
        status=item["status"],
        url=item["url"],
        reason=reason(item["why"], root_type=root_type, item_type=item["type"]),
        origin=describe_label(item["provenance"]),
        excerpt=item["excerpt"],
        rank=item["rank"],
        suggested=suggested,
        can_decide=suggested and allowed.get(item["type"], False),
        both_issues=root_type == ISSUE and item["type"] == ISSUE,
    )


# ---------------------------------------------------------------------------
# The reason in words
# ---------------------------------------------------------------------------
#
# A line's ``why`` is the edge kinds on the way to it, each read from where its
# step starts (``typed_link:documented_by``: the item documents the root;
# ``relation:blocked``: the root is blocked by the item; ``parent``). One step
# reads as what the item is to the root ("documents this issue", "blocks this
# issue"); two steps as the way there ("through the parent issue: implements
# it"). The middle item's type is not in the pack, so it is named by the edge
# kind that reaches it.

Phrase = Callable[[str, str], str]


def _this(root_type: str) -> str:
    if root_type == ISSUE:
        return _("this issue")
    if root_type == WIKI_PAGE:
        return _("this page")
    return _("this decision")


def _in_this(root_type: str) -> str:
    if root_type == WIKI_PAGE:
        return _("on this page")
    if root_type == ISSUE:
        return _("in this issue")
    return _("in this decision")


def _about(template: Callable[[], str], where: Callable[[str], str] = _this) -> Phrase:
    """A phrase that names the root: ``template`` holds ``%(this)s``."""
    return lambda root_type, _item: template() % {"this": where(root_type)}


def _decided_in(root_type: str, item_type: str) -> str:
    if item_type != DECISION:
        return _("where %(this)s was decided") % {"this": _this(root_type)}
    return _("decided %(in_this)s") % {"in_this": _in_this(root_type)}


def _decision_link(what: str) -> Phrase:
    def phrase(root_type: str, item_type: str) -> str:
        if item_type != DECISION:  # the root is the decision: a decision link always starts there
            if what == "implemented_by":
                return _("implements this decision")
            if what == "documented_in":
                return _("documents this decision")
            return _("linked to this decision")
        if what == "implemented_by":
            return _("decision %(this)s implements") % {"this": _this(root_type)}
        if what == "documented_in":
            return _("decision documented %(in_this)s") % {"in_this": _in_this(root_type)}
        return _("related decision")

    return phrase


def _fixed(text: Callable[[], str]) -> Phrase:
    return lambda _root, _item: text()


_ONE_STEP: dict[str, Phrase] = {
    "relation:blocks": _fixed(lambda: _("blocked by this issue")),
    "relation:blocked": _fixed(lambda: _("blocks this issue")),
    "relation:precedes": _fixed(lambda: _("follows this issue")),
    "relation:follows": _fixed(lambda: _("precedes this issue")),
    "relation:relates": _fixed(lambda: _("related issue")),
    "relation:duplicates": _fixed(lambda: _("duplicated by this issue")),
    "relation:duplicated": _fixed(lambda: _("duplicates this issue")),
    "relation:copied_to": _fixed(lambda: _("copy of this issue")),
    "relation:copied_from": _fixed(lambda: _("this issue is a copy of it")),
    "parent": _fixed(lambda: _("parent issue")),
    "child": _fixed(lambda: _("subtask")),
    "typed_link:documents": _about(lambda: _("documented by %(this)s")),
    "typed_link:documented_by": _about(lambda: _("documents %(this)s")),
    "typed_link:implements": _about(lambda: _("implemented by %(this)s")),
    "typed_link:implemented_by": _about(lambda: _("implements %(this)s")),
    "typed_link:decided_in": _about(lambda: _("where %(this)s was decided")),
    "typed_link:decides": _about(lambda: _("decided %(this)s"), _in_this),
    "typed_link:supersedes": _about(lambda: _("superseded by %(this)s")),
    "typed_link:superseded_by": _about(lambda: _("supersedes %(this)s")),
    "typed_link:see_also": _fixed(lambda: _("see also")),
    "decided_in": _decided_in,
    "decision_link:implemented_by": _decision_link("implemented_by"),
    "decision_link:documented_in": _decision_link("documented_in"),
    "decision_link:relates": _decision_link("relates"),
    "supersedes": _about(lambda: _("superseded by %(this)s")),
    "superseded_by": _about(lambda: _("supersedes %(this)s")),
    "wiki_link": _fixed(lambda: _("linked in the text")),
    "mention": _fixed(lambda: _("linked in the text")),
    "attachment_link": _fixed(lambda: _("linked in the text")),
    "mentions": _fixed(lambda: _("mentioned here")),
    "similar": _fixed(lambda: _("similar content")),
}

_DECISION_STEPS = frozenset({"decided_in", "decision_link", "supersedes", "superseded_by"})

#: The item a two-step way goes through, named by the first step's kind.
_STEP_NAMES: dict[str, Callable[[], str]] = {
    "relation": lambda: _("a related issue"),
    "parent": lambda: _("the parent issue"),
    "child": lambda: _("a subtask"),
    "typed_link": lambda: _("a linked page or issue"),
}

#: The last step of a two-step way, as the middle item sees it ("it" is the middle item).
_STEP_WORDS: dict[str, Callable[[], str]] = {
    "parent": lambda: _("its parent issue"),
    "child": lambda: _("its subtask"),
    "typed_link:documents": lambda: _("documented by it"),
    "typed_link:documented_by": lambda: _("documents it"),
    "typed_link:implements": lambda: _("implemented by it"),
    "typed_link:implemented_by": lambda: _("implements it"),
    "typed_link:decided_in": lambda: _("where it was decided"),
    "typed_link:decides": lambda: _("decided there"),
    "typed_link:supersedes": lambda: _("superseded by it"),
    "typed_link:superseded_by": lambda: _("supersedes it"),
    "typed_link:see_also": lambda: _("see also"),
    "decided_in": lambda: _("decided there"),
    "decision_link:implemented_by": lambda: _("decision it implements"),
    "decision_link:documented_in": lambda: _("decision documented there"),
    "decision_link:relates": lambda: _("related decision"),
    "supersedes": lambda: _("superseded by it"),
    "superseded_by": lambda: _("supersedes it"),
}

_PEOPLE: dict[str, Callable[[], str]] = {
    "assigned_to": lambda: _("assignee"),
    "authored": lambda: _("author"),
    "commented": lambda: _("commented"),
    "edited": lambda: _("edited the page"),
    "logged_time": lambda: _("logged time"),
}


def reason(why: list[str], *, root_type: str, item_type: str) -> str:
    """The reason a row is in the panel, in words; see the comment above."""
    if item_type == "user":
        return ", ".join(_PEOPLE[kind]() if kind in _PEOPLE else _("took part") for kind in why)
    if not why:
        return ""
    if len(why) == 1:
        return _one_step(why[0], root_type, item_type)
    return _("through %(first)s: %(last)s") % {"first": _middle(why[0], root_type), "last": _step_word(why[-1])}


def _middle(code: str, root_type: str) -> str:
    kind = code.split(":", 1)[0]
    if kind in _DECISION_STEPS:
        # From a decision the decision log reaches an issue or a page; from anything else, a decision.
        return _("a linked page or issue") if root_type == DECISION else _("a decision")
    name = _STEP_NAMES.get(kind)
    return name() if name is not None else _("a linked item")


def _one_step(code: str, root_type: str, item_type: str) -> str:
    phrase = _ONE_STEP.get(code)
    if phrase is not None:
        return phrase(root_type, item_type)
    return _("related issue") if code.startswith("relation:") else _("linked")


def _step_word(code: str) -> str:
    word = _STEP_WORDS.get(code)
    return word() if word is not None else _("linked")
