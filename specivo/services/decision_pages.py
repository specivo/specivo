"""The decision log's web pages: the list's filters, a decision as rows a template prints, who recorded it.

Everything here starts from :func:`specivo.services.decision_views.decisions_out`,
so a page shows exactly what the REST API shows the same reader: a source or
a link target the reader may not open is absent, deciders hidden from the
reader are "someone", and people are named only to signed-in readers.

**Who recorded it** (:func:`recorded`) is one of four states, each with its
own words and its own screen-reader sentence, so a reader can tell them apart
without seeing the colour or the icon:

- ``person``: "Recorded by alex";
- ``on_behalf``: "Recorded by claude-code on behalf of alex";
- ``autonomous``: "Recorded by build-bot (autonomous)";
- ``unknown``: an agent whose person was not recorded, or a record with no
  known author ("Recorded by build-bot, on behalf of: unknown").

The same states describe each link ("Added by ...") and who accepted a
decision ("Accepted by ...").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from specivo.core.i18n import gettext as _
from specivo.core.time_window import TimeWindow
from specivo.models.decision import (
    LINK_DOCUMENTED_IN,
    LINK_IMPLEMENTED_BY,
    LINK_RELATES,
    STATUS_ACCEPTED,
    STATUS_PROPOSED,
    STATUS_REJECTED,
    STATUS_SUPERSEDED,
    STATUSES,
)
from specivo.models.provenance import ORIGIN_AGENT, ORIGIN_PERSON
from specivo.services import link_provenance
from specivo.services.decision_service import CURRENT_STATUSES, DecisionFilters, DecisionService
from specivo.services.decision_views import decisions_out
from specivo.services.entity_link_types import decision_url

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.decision import Decision
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.decision import DeciderOut, DecisionLinkOut, DecisionOut

_decisions = DecisionService()

STATUS_CURRENT = "current"
STATUS_ALL = "all"
#: The values of the list's status filter, in the order the select offers them.
STATUS_FILTERS: tuple[str, ...] = (STATUS_CURRENT, STATUS_ALL, *STATUSES)
#: The list's period filter: how many days back from today.
PERIODS: dict[str, int] = {"30d": 30, "90d": 90, "365d": 365}
#: The longest text the search and decider filters keep.
FILTER_MAX = 200

STATE_PERSON = "person"
STATE_ON_BEHALF = "on_behalf"
STATE_AUTONOMOUS = "autonomous"
STATE_UNKNOWN = "unknown"

LINK_ORDER: tuple[str, ...] = (LINK_IMPLEMENTED_BY, LINK_DOCUMENTED_IN, LINK_RELATES)


def status_labels() -> dict[str, str]:
    return {
        STATUS_PROPOSED: _("Proposed"),
        STATUS_ACCEPTED: _("Accepted"),
        STATUS_SUPERSEDED: _("Superseded"),
        STATUS_REJECTED: _("Rejected"),
    }


def status_filter_labels() -> dict[str, str]:
    return {STATUS_CURRENT: _("Current (proposed and accepted)"), STATUS_ALL: _("Any status"), **status_labels()}


def period_labels() -> dict[str, str]:
    return {"": _("Any time"), "30d": _("Last 30 days"), "90d": _("Last 90 days"), "365d": _("Last 12 months")}


def link_type_labels() -> dict[str, str]:
    return {
        LINK_IMPLEMENTED_BY: _("Implemented by"),
        LINK_DOCUMENTED_IN: _("Documented in"),
        LINK_RELATES: _("Related"),
    }


# ---------------------------------------------------------------------------
# The list's filters
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListQuery:
    """The list's filters as the address gives them; unknown values fall back to the defaults."""

    status: str = STATUS_CURRENT
    period: str = ""
    decider: str = ""
    q: str = ""

    def filters(self, now: datetime | None = None) -> DecisionFilters:
        if self.status == STATUS_CURRENT:
            statuses: tuple[str, ...] = CURRENT_STATUSES
        elif self.status == STATUS_ALL:
            statuses = ()
        else:
            statuses = (self.status,)
        window = TimeWindow()
        if self.period in PERIODS:
            window = TimeWindow(since=(now or datetime.now(UTC)) - timedelta(days=PERIODS[self.period]))
        return DecisionFilters(statuses=statuses, window=window, decider=self.decider or None, q=self.q or None)

    def pairs(self) -> list[tuple[str, str]]:
        """The filters that differ from the defaults, for the address and the pager."""
        pairs: list[tuple[str, str]] = []
        if self.status != STATUS_CURRENT:
            pairs.append(("status", self.status))
        for name in ("period", "decider", "q"):
            value = getattr(self, name)
            if value:
                pairs.append((name, value))
        return pairs

    @property
    def narrowed(self) -> bool:
        """Whether any filter but the default status is set."""
        return bool(self.period or self.decider or self.q)


def make_query(status: str, period: str, decider: str, q: str) -> ListQuery:
    return ListQuery(
        status=status if status in STATUS_FILTERS else STATUS_CURRENT,
        period=period if period in PERIODS else "",
        decider=decider.strip()[:FILTER_MAX],
        q=q.strip()[:FILTER_MAX],
    )


# ---------------------------------------------------------------------------
# Who recorded it
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Recorded:
    """One "Recorded by" (or "Added by", "Accepted by") line: its state, its words, and the sentence read out."""

    state: str
    text: str
    explain: str


def _state(shape: dict[str, Any]) -> str:
    if shape["origin"] == ORIGIN_PERSON:
        return STATE_PERSON
    if shape["origin"] != ORIGIN_AGENT:
        return STATE_UNKNOWN
    if shape.get("autonomous"):
        return STATE_AUTONOMOUS
    person = shape.get("on_behalf_of")
    if person and person != link_provenance.UNKNOWN_PERSON:
        return STATE_ON_BEHALF
    return STATE_UNKNOWN


def _explain(state: str) -> str:
    return {
        STATE_PERSON: _("A person did this themselves."),
        STATE_ON_BEHALF: _("An agent did this for a person."),
        STATE_AUTONOMOUS: _("An agent did this on its own, for no person."),
        STATE_UNKNOWN: _("It is not known for whom this was done."),
    }[state]


def recorded(shape: dict[str, Any] | None, verb: str = "recorded") -> Recorded | None:
    """The line for who recorded a decision (*verb* ``recorded``) or added a link (``added``); None for no shape."""
    if shape is None:
        return None
    state = _state(shape)
    who = link_provenance.recorded_label(shape)
    if who is None and shape.get("origin") == link_provenance.ORIGIN_PERSON:
        # Only the anonymous reader gets here: a user hidden by the directory is "a person" in the shape.
        text = _("Recorded by someone") if verb == "recorded" else _("Added by someone")
    elif who is None:
        text = _("Recorded by someone not known") if verb == "recorded" else _("Added by someone not known")
    elif verb == "recorded":
        text = _("Recorded by %(who)s") % {"who": who}
    else:
        text = _("Added by %(who)s") % {"who": who}
    return Recorded(state, text, _explain(state))


def accepted(shape: dict[str, Any] | None) -> Recorded | None:
    """ "Accepted by priya", or by an agent for a person; None when nobody accepted it (a person's own record)."""
    if shape is None or not shape.get("confirmed_by"):
        return None
    raw_who = shape["confirmed_by"]
    raw_person = shape.get("confirmed_on_behalf_of")
    hidden = link_provenance.HIDDEN_PERSON
    # Two people hidden from the reader both read "a person": an agent's accept is still told as one.
    if raw_person and (raw_person != raw_who or raw_who == hidden):
        agent = _("an agent") if raw_who == hidden else raw_who
        person = link_provenance.person_name(raw_person)
        return Recorded(
            STATE_ON_BEHALF,
            _("Accepted by %(who)s on behalf of %(name)s") % {"who": agent, "name": person},
            _explain(STATE_ON_BEHALF),
        )
    who = link_provenance.person_name(raw_who)
    return Recorded(STATE_PERSON, _("Accepted by %(who)s") % {"who": who}, _explain(STATE_PERSON))


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


def decider_names(deciders: list[DeciderOut]) -> list[str]:
    """Each decider as a reader may see them: a user's name, a free-text name, or "a person" when hidden."""
    out: list[str] = []
    for decider in deciders:
        if decider.hidden:
            out.append(_("a person"))
        else:
            out.append(decider.display_name or decider.login or decider.name or _("someone"))
    return out


def deciders_text(deciders: list[DeciderOut]) -> str:
    """The deciders as the form edits them: logins and names, comma-separated (hidden users left out)."""
    return ", ".join(_decider_token(d) for d in deciders if not d.hidden and (d.login or d.name))


def _decider_token(d: DeciderOut) -> str:
    """A login as is; a name in double quotes when it holds a separator, so it reads back as one name."""
    if d.login:
        return d.login
    name = (d.name or "").replace('"', "'")
    return f'"{name}"' if any(sep in name for sep in ",;") else name


@dataclass(slots=True)
class LinkRow:
    id: int
    ref: str
    title: str
    status: str | None
    url: str | None
    added: Recorded | None


@dataclass(slots=True)
class DecisionRow:
    """A decision as the list, the page and the item blocks print it."""

    out: DecisionOut
    url: str
    recorded: Recorded | None
    accepted: Recorded | None
    deciders: list[str]
    links: dict[str, list[LinkRow]] = field(default_factory=dict)

    @property
    def link_count(self) -> int:
        return sum(len(rows) for rows in self.links.values())


def _link_row(link: DecisionLinkOut) -> LinkRow:
    return LinkRow(link.id, link.target, link.title, link.status, link.url, recorded(link.provenance, "added"))


def row_of(out: DecisionOut) -> DecisionRow:
    links: dict[str, list[LinkRow]] = {name: [] for name in LINK_ORDER}
    for link in out.links:
        links[link.link_type].append(_link_row(link))
    return DecisionRow(
        out=out,
        url=decision_url(out.project_key, out.number),
        recorded=recorded(out.provenance),
        accepted=accepted(out.provenance),
        deciders=decider_names(out.deciders),
        links=links,
    )


async def rows_for(session: AsyncSession, reader: User, decisions: list[Decision]) -> list[DecisionRow]:
    return [row_of(out) for out in await decisions_out(session, reader, decisions)]


@dataclass(slots=True)
class ListPage:
    rows: list[DecisionRow]
    total: int
    any_decision: bool


async def list_page(
    session: AsyncSession, reader: User, project: Project, query: ListQuery, *, offset: int, limit: int
) -> ListPage:
    """One page of the list with *query*'s filters, and whether the project has any decision the filters hide."""
    decisions, total = await _decisions.page(session, reader, project, query.filters(), offset=offset, limit=limit)
    any_decision = total > 0
    if not any_decision:
        _rows, everything = await _decisions.page(session, reader, project, DecisionFilters(), offset=0, limit=1)
        any_decision = everything > 0
    return ListPage(await rows_for(session, reader, decisions), total, any_decision)
