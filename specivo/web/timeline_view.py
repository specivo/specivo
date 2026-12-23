"""What a project's timeline page shows: its URL state and the table's text for violated dependencies.

The page (:mod:`specivo.web.pages.timeline`) keeps its whole state in the
query string, so a link, a reload and the browser's Back give the same view:

- ``group``: ``version`` (the default), ``parent``, ``assignee`` or ``none``;
- ``zoom``: ``day``, ``week`` (the default) or ``month``: how much of the time
  axis the chart shows at first (the chart changes it without a request);
- ``version`` / ``sprint``: an id or ``none``; ``assignee``: a login, ``me``
  or ``none``; ``status``: ``open``, ``closed`` or ``all`` (the default);
- ``since`` / ``until``: the window, as the timeline endpoint reads them.

Everything but ``zoom`` is passed on to the endpoint as it is
(:meth:`TimelineState.api_pairs`), so the table the server renders and the
chart the browser draws show the same rows. Values out of range fall back to
their defaults instead of failing: the page is reached by links.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from specivo.core.time_window import MAX_BOUND_CHARS
from specivo.services.timeline_layout import DEFAULT_GROUPING, GROUPINGS
from specivo.services.timeline_service import NONE, STATUS_ALL, STATUS_CLOSED, STATUS_OPEN, Dependency, parse_id

ZOOM_DAY, ZOOM_WEEK, ZOOM_MONTH = "day", "week", "month"
#: The zoom presets, in the toolbar's order.
ZOOMS = (ZOOM_DAY, ZOOM_WEEK, ZOOM_MONTH)
DEFAULT_ZOOM = ZOOM_WEEK
#: The status choices of the filter, in its order (the endpoint takes ids and names too).
STATUS_CHOICES = (STATUS_ALL, STATUS_OPEN, STATUS_CLOSED)
#: The longest login read from the URL (the endpoint's own limit).
_MAX_LOGIN_CHARS = 200
#: The filters, in the order a URL names them.
FILTERS = ("version", "sprint", "assignee", "status", "since", "until")


@dataclass(frozen=True, slots=True)
class TimelineState:
    """The view a timeline URL names (see the module docstring); defaults are left out of URLs."""

    group: str = DEFAULT_GROUPING
    zoom: str = DEFAULT_ZOOM
    version: str = ""
    sprint: str = ""
    assignee: str = ""
    status: str = ""
    since: str = ""
    until: str = ""

    def _query(self, *, zoom: bool) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self.group != DEFAULT_GROUPING:
            out.append(("group", self.group))
        if zoom and self.zoom != DEFAULT_ZOOM:
            out.append(("zoom", self.zoom))
        out += [(name, getattr(self, name)) for name in FILTERS if getattr(self, name)]
        return out

    def api_pairs(self) -> list[tuple[str, str]]:
        """The query of the timeline endpoint for this state: the grouping and the filters."""
        return self._query(zoom=False)

    def pairs(self, **changes: object) -> list[tuple[str, str]]:
        """The page's query parameters of this state with *changes* applied, defaults left out."""
        return replace(self, **changes)._query(zoom=True)  # type: ignore[arg-type]

    def url(self, path: str, **changes: object) -> str:
        """*path* with this state's query (and *changes*)."""
        query = urlencode(self.pairs(**changes))
        return f"{path}?{query}" if query else path

    def api_url(self, key: str) -> str:
        """The timeline endpoint of project *key* for this state."""
        query = urlencode(self.api_pairs())
        path = f"/api/v1/projects/{key}/timeline/"
        return f"{path}?{query}" if query else path

    @property
    def filtered(self) -> bool:
        """Whether any filter (not the grouping or the zoom) is set."""
        return any(getattr(self, name) for name in FILTERS)


def _choice(value: str, allowed: Iterable[str], default: str) -> str:
    wanted = value.strip().lower()
    return wanted if wanted in allowed else default


def _id_or_none(value: str) -> str:
    """An id (:func:`parse_id`, in its canonical form) or ``none``; anything else is dropped (no filter)."""
    text = value.strip().lower()
    if text == NONE:
        return text
    wanted = parse_id(text)
    return str(wanted) if wanted is not None else ""


def _bound(value: str) -> str:
    text = value.strip()
    return text if len(text) <= MAX_BOUND_CHARS else ""


def parse_state(params: Mapping[str, str]) -> TimelineState:
    """The state of a timeline URL's query *params*; bad values become their defaults."""

    def get(name: str) -> str:
        return params.get(name) or ""

    assignee = get("assignee").strip()
    return TimelineState(
        group=_choice(get("group"), GROUPINGS, DEFAULT_GROUPING),
        zoom=_choice(get("zoom"), ZOOMS, DEFAULT_ZOOM),
        version=_id_or_none(get("version")),
        sprint=_id_or_none(get("sprint")),
        assignee=assignee if len(assignee) <= _MAX_LOGIN_CHARS else "",
        status=_choice(get("status"), (STATUS_OPEN, STATUS_CLOSED), ""),
        since=_bound(get("since")),
        until=_bound(get("until")),
    )


def violated_predecessors(dependencies: Iterable[Dependency]) -> dict[str, list[str]]:
    """For each row ref, the refs of the predecessors whose ``precedes`` relation it breaks, in order."""
    out: dict[str, list[str]] = {}
    for dep in dependencies:
        if dep.violated:
            out.setdefault(dep.successor, []).append(dep.predecessor)
    return out


def followed_predecessors(dependencies: Iterable[Dependency]) -> dict[str, list[Dependency]]:
    """For each row ref, the ``precedes`` relations it keeps (not broken), in order: the table names them."""
    out: dict[str, list[Dependency]] = {}
    for dep in dependencies:
        if not dep.violated:
            out.setdefault(dep.successor, []).append(dep)
    return out
