"""Shared pieces of the two issue boards: the board view of the issue list and the sprint board.

Both pages and their fragment endpoints (``specivo.web.partials.boards``)
render ``pages/issues/_board.html`` from the context built here, so a
fragment fetched after a live event is exactly what a reload would show for
the same reader and query string.

Each status lane pages on its own: the board loads the first page of every
lane (``IssueService.board_lanes``, a constant number of queries), and a
lane's pager fetches another page of that lane alone from the lane endpoint
(``.../board/lanes/<status id>/?page=N`` with the board's filters), which
htmx swaps in place of the lane. The page URL never changes. A live refresh
sends the lane pages on screen as ``lanes=<status id>:<page>,...``.

The "changed" chip on a card names who made the latest change to the issue,
read from its latest journal entry with field changes that the reader may
read. The name appears only when the reader may list that person
(``visible_users_clause``); a service account or a system automation is
labelled as one. Cards of issues the reader cannot see are never rendered, so
they never get a chip either.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.core.utils import safe_int
from specivo.models.journal import Journal, JournalDetail
from specivo.models.user import User
from specivo.services.issue_list_filters import (
    normalize_assignee_param,
    normalize_version_param,
    parse_assignee,
    parse_id,
    parse_version,
)
from specivo.services.journal_service import JournalService
from specivo.services.user_listing import visible_users_clause

if TYPE_CHECKING:
    from starlette.datastructures import QueryParams

    from specivo.models.issue import Issue
    from specivo.models.lookups import IssueStatus
    from specivo.services.issue_service import BoardLanes

#: Most issue ids one fragment request may ask a chip for; the rest are ignored.
MAX_CHANGED_IDS = 50
#: Query parameters that belong to the live refresh, never to the board's own links.
LIVE_PARAMS = frozenset({"changed"})


@dataclass(frozen=True, slots=True)
class ChangeChip:
    """What a highlighted card says about its latest change."""

    text: str  # on the card: "Maya Chen moved this to In Progress"
    announce: str  # for the live region: "ACME-12 moved to In Progress by Maya Chen"


def parse_changed_ids(raw: str | None) -> list[int]:
    """The issue ids of ``changed=12,15`` in order, without duplicates, at most :data:`MAX_CHANGED_IDS`.

    Anything that is not a positive integer is skipped; the request is never
    refused for it, because the ids only decide which cards get a chip.
    """
    if not raw:
        return []
    out: list[int] = []
    seen: set[int] = set()
    # Bounded before splitting, so a huge parameter costs nothing.
    for part in raw[: MAX_CHANGED_IDS * 12].split(","):
        part = part.strip()
        if not part.isdigit() or len(part) > 10:
            continue
        value = int(part)
        if value <= 0 or value in seen:
            continue
        seen.add(value)
        out.append(value)
        if len(out) >= MAX_CHANGED_IDS:
            break
    return out


@dataclass(frozen=True, slots=True)
class IssueListQuery:
    """The issue list's filters as the page and its board fragment read them from the query string."""

    status: str = "open"
    tracker_id: str = ""
    assigned_to_id: str = ""
    priority_id: str = ""
    tag_id: str = ""
    fixed_version_id: str = ""
    sort: str = "created_at:desc"
    per_page: int = 25
    view: str = "list"
    board_per_col: int = 10

    def params(self) -> dict[str, str]:
        """The filters as they are written back into links (chips, pagination, saved filter tabs).

        Canonical spellings, unparseable values dropped; "me" stays "me" so a
        shared link means "the reader", whoever that is.
        """
        return {
            "status": self.status,
            "tracker_id": str(safe_int(self.tracker_id) or ""),
            "assigned_to_id": normalize_assignee_param(self.assigned_to_id),
            "priority_id": str(safe_int(self.priority_id) or ""),
            "tag_id": str(parse_id(self.tag_id) or ""),
            "fixed_version_id": normalize_version_param(self.fixed_version_id),
            "sort": self.sort,
            "per_page": str(self.per_page),
            "view": self.view,
            "board_per_col": str(self.board_per_col) if self.view == "board" else "",
        }

    def filters(self, reader: User) -> dict[str, Any]:
        """The filters for ``IssueService.list_issues``; "me" matches nothing for an anonymous visitor."""
        filters: dict[str, Any] = {"status": self.status}
        if safe_int(self.tracker_id) is not None:
            filters["tracker_id"] = safe_int(self.tracker_id)
        assignee = parse_assignee(self.assigned_to_id, me_id=reader.id)
        if assignee is not None:
            filters["assigned_to_id"] = assignee
        if safe_int(self.priority_id) is not None:
            filters["priority_id"] = safe_int(self.priority_id)
        if parse_id(self.tag_id) is not None:
            filters["tag_id"] = parse_id(self.tag_id)
        version = parse_version(self.fixed_version_id)
        if version is not None:
            filters["version_id"] = version
        return filters


#: Query parameters a board link never carries on: the live refresh's own and the lane pages.
BOARD_STATE_PARAMS = LIVE_PARAMS | {"lanes", "page"}
#: Most lanes one ``lanes=`` parameter may name; the rest are ignored.
MAX_LANE_PAGES = 50


def parse_lane_pages(raw: str | None) -> dict[int, int]:
    """Lane pages from ``lanes=3:2,5:4`` (status id ``:`` page), for a live refresh that keeps them.

    Pages are 1-based; anything malformed is skipped, never refused, because
    the value only decides which page of a lane a refreshed board shows.
    """
    pages: dict[int, int] = {}
    if not raw:
        return pages
    for part in raw[: MAX_LANE_PAGES * 20].split(","):
        sid, _, page = part.strip().partition(":")
        if not (sid.isdigit() and page.isdigit()) or len(sid) > 10 or len(page) > 6:
            continue
        if int(page) > 1:
            pages[int(sid)] = int(page)
        if len(pages) >= MAX_LANE_PAGES:
            break
    return pages


def live_query(query_params: QueryParams) -> str:
    """The board's filters as a query string: the page's parameters without the live refresh's or the lanes'.

    Kept on the fragment URL and on every lane link, so both apply the same filters as the page.
    """
    return urlencode([(k, v) for k, v in query_params.multi_items() if k not in BOARD_STATE_PARAMS])


def board_context(
    *,
    lanes: BoardLanes,
    statuses: Sequence[IssueStatus],
    board_per_col: int,
    lane_path: str,
    query: str,
    board_ids: Sequence[int] | None = None,
    chips: Mapping[int, ChangeChip] | None = None,
    page_path: str | None = None,
    moves: Mapping[int, Sequence[int]] | None = None,
) -> dict[str, Any]:
    """The variables ``pages/issues/_board.html`` and ``_board_lane.html`` render the lanes from.

    *lane_path* is the application path of the lane endpoint, ending in
    ``/lanes/`` (a status id and ``/`` follow); *query* the board's filters
    (:func:`live_query`), kept on every lane link. *board_ids* are the ids
    the live board treats as on the board (the sprint board passes every
    issue of the sprint); by default the cards shown.

    *page_path* (the board page's own path) makes the lane links reload that
    page with the lane pages in ``lanes=`` instead of fetching a lane: for an
    anonymous reader, who may open the board but no partial. *moves*
    (:func:`move_targets`) makes the cards draggable to those lanes; None
    for a reader who may move nothing.
    """
    shown = [issue for cards in lanes.cards.values() for issue in cards]
    done_ids = {s.id for s in statuses if s.is_done}
    return {
        "statuses": list(statuses),
        "board_columns": lanes.cards,
        "board_counts": lanes.counts,
        "board_lane_pages": lanes.pages,
        "board_total": lanes.total,
        "board_done": sum(n for sid, n in lanes.counts.items() if sid in done_ids),
        "board_issue_ids": list(board_ids) if board_ids is not None else [i.id for i in shown],
        "board_per_col": board_per_col,
        "board_lane_path": lane_path,
        "board_query": query,
        "board_chips": dict(chips or {}),
        "board_page_path": page_path,
        "board_moves": {k: list(v) for k, v in moves.items()} if moves is not None else None,
    }


async def move_targets(
    session: AsyncSession, reader: User, project_id: int, cards: Sequence[Issue], status_ids: Sequence[int]
) -> dict[int, list[int]] | None:
    """The lanes each card may be moved to by *reader*, or None when the reader may move no card.

    Mirrors the checks the issue update makes (``WorkflowService``): edit_issues
    in the project, then the workflow's allowed statuses for the card's tracker,
    the reader's roles and its current status (every status for an admin, or
    when no workflow is set up). The server checks the move again; this only
    decides which lanes the board offers. Allowed statuses are cached per
    tracker, role and status, so the cost grows with the distinct tracker and
    status pairs on the page, not with the cards.
    """
    from specivo.services.permission_service import Permission, check_permission
    from specivo.services.workflow_service import WorkflowService

    if reader.is_anonymous or not await check_permission(reader, project_id, Permission.EDIT_ISSUES, session):
        return None
    workflow = WorkflowService()
    open_to_all = workflow.bypasses(reader, project_id) or not await workflow._has_any_transitions(session)
    role_ids = [] if open_to_all else await workflow.role_ids(session, reader, project_id)
    allowed: dict[tuple[int, int], list[int]] = {}
    targets: dict[int, list[int]] = {}
    for card in cards:
        pair = (card.tracker_id, card.status_id)
        if pair not in allowed:
            if open_to_all:
                allowed[pair] = list(status_ids)
            elif role_ids:
                allowed[pair] = await workflow.get_allowed_statuses(session, card.tracker_id, role_ids, card.status_id)
            else:
                allowed[pair] = []
        targets[card.id] = [sid for sid in allowed[pair] if sid != card.status_id and sid in status_ids]
    return targets


async def board_moves(
    session: AsyncSession, reader: User, project_id: int, lanes: BoardLanes
) -> dict[int, list[int]] | None:
    """:func:`move_targets` for the cards of *lanes*, against every status."""
    from specivo.models.lookups import IssueStatus

    if reader.is_anonymous:
        return None
    status_ids = list((await session.execute(select(IssueStatus.id))).scalars())
    cards = [issue for issue_cards in lanes.cards.values() for issue in issue_cards]
    return await move_targets(session, reader, project_id, cards, status_ids)


def project_lane_path(project_key: str) -> str:
    """The application path the project board's lane URLs start with (a status id and ``/`` follow)."""
    return f"/partials/projects/{project_key}/issues/board/lanes/"


def sprint_lane_path(project_key: str, sprint_id: int) -> str:
    """The application path the sprint board's lane URLs start with (a status id and ``/`` follow)."""
    return f"/partials/projects/{project_key}/sprints/{sprint_id}/board/lanes/"


def live_config(
    reader: User, *, project_key: str, fragment_path: str, query: str, sprint_id: int | None = None
) -> dict[str, Any] | None:
    """What the ``liveBoard`` component needs, or None for an anonymous visitor (who gets no live updates).

    *fragment_path* is the application path of the fragment endpoint (the
    template adds the URL prefix); *query* is the page's query string without
    the live parameters, so a refresh keeps the filters. The component adds
    the lane pages on screen (``lanes=``) to each refresh.
    """
    if reader.is_anonymous:
        return None
    from specivo.services.notification_preferences import live_announcements

    return {
        "topic": f"project:{project_key}",
        "fragment_url": f"{fragment_path}?{query}" if query else fragment_path,
        "sprint_id": sprint_id,
        "announce": live_announcements(reader),
        "i18n": {
            "pill": plural_forms("Board updated, %(num)s change. Refresh", "Board updated, %(num)s changes. Refresh"),
            "updated": _("The board was updated."),
            "more": plural_forms("and %(num)s more change", "and %(num)s more changes"),
        },
    }


#: Counts tried to find a sample number for each plural category of a language.
_PLURAL_SAMPLES = range(201)


def plural_forms(singular: str, plural: str) -> dict[str, str]:
    """*singular*/*plural* translated for every CLDR plural category of the active language.

    Keyed by category ("one", "few", "many", "other", ...), each rendered
    through ``ngettext`` with a count of that category, so the browser picks
    the right form with ``Intl.PluralRules`` for any count (a language with
    more than two forms included). The text keeps its ``%(num)s``.
    """
    from babel import Locale, UnknownLocaleError

    from specivo.core.i18n import get_locale

    try:
        locale = Locale.parse(get_locale().replace("-", "_"))
    except ValueError, UnknownLocaleError:
        locale = Locale.parse("en")
    forms: dict[str, str] = {}
    for count in _PLURAL_SAMPLES:
        category = locale.plural_form(count)
        if category not in forms:
            forms[category] = ngettext(singular, plural, count)
    # Whole counts never reach "other" in some languages; keep a fallback for the browser.
    forms.setdefault("other", ngettext(singular, plural, 5))
    return forms


def project_board_empty(anonymous: bool) -> dict[str, str]:
    """What the issue list's board says when no issue matches."""
    return {
        "board_empty_title": _("No issues found"),
        "board_empty_text": "" if anonymous else _("Create your first issue to get started."),
    }


def sprint_board_empty() -> dict[str, str]:
    """What the sprint board says when the sprint holds no issue the reader sees."""
    return {"board_empty_card": _("No issues in this sprint. Assign issues from the backlog to get started.")}


def _is_automated(user: User) -> bool:
    return bool(user.is_service_account) or str(user.login).startswith("$")


def _actor_name(user: User | None, automated_hidden: bool = False) -> str | None:
    """The name a chip shows for *user*, labelled when it is an automated account.

    None for a person the reader may not list; an automated account the
    reader may not list is just "Automation" (*automated_hidden*), which says
    what made the change without naming the account.
    """
    if user is None:
        return _("Automation") if automated_hidden else None
    name = user.display_name or user.login
    if _is_automated(user):
        return _("%(name)s (automation)") % {"name": name}
    return name


def _chip(kind: str, key: str, name: str | None, status: str | None) -> ChangeChip:
    if kind == "moved":
        if name:
            return ChangeChip(
                _("%(name)s moved this to %(status)s") % {"name": name, "status": status},
                _("%(key)s moved to %(status)s by %(name)s") % {"key": key, "status": status, "name": name},
            )
        return ChangeChip(
            _("Moved to %(status)s") % {"status": status},
            _("%(key)s moved to %(status)s") % {"key": key, "status": status},
        )
    if kind == "created":
        if name:
            return ChangeChip(
                _("%(name)s created this") % {"name": name},
                _("%(key)s created by %(name)s") % {"key": key, "name": name},
            )
        return ChangeChip(_("Created"), _("%(key)s created") % {"key": key})
    if name:
        return ChangeChip(
            _("%(name)s updated this") % {"name": name},
            _("%(key)s updated by %(name)s") % {"key": key, "name": name},
        )
    return ChangeChip(_("Updated"), _("%(key)s updated") % {"key": key})


async def change_chips(
    session: AsyncSession,
    reader: User,
    project_id: int,
    issues: Sequence[Issue],
    changed_ids: Sequence[int],
    statuses: Sequence[IssueStatus],
) -> dict[int, ChangeChip]:
    """Chips for the cards of *changed_ids* among *issues* (the issues the reader sees on this board).

    An id that is not among *issues* gets nothing: the reader cannot see that
    issue here, so nothing about it is read. The reader's own latest change
    gets no chip (the highlight is enough). A constant number of queries.
    """
    wanted = set(changed_ids)
    shown = {i.id: i for i in issues if i.id in wanted}
    if not shown:
        return {}

    readable = await JournalService().readable_clause(session, reader, project_id)
    has_changes = select(JournalDetail.journal_id).where(JournalDetail.journal_id == Journal.id).exists()
    latest_stmt = (
        select(Journal.id, Journal.issue_id, Journal.user_id)
        .where(Journal.issue_id.in_(shown), has_changes, readable, ~Journal.is_description_baseline)
        .order_by(Journal.issue_id, Journal.created_at.desc(), Journal.id.desc())
        .ext(distinct_on(Journal.issue_id))
    )
    latest = {int(r.issue_id): (int(r.id), int(r.user_id)) for r in (await session.execute(latest_stmt)).all()}

    moved_to: dict[int, str | None] = {}
    if latest:
        status_rows = await session.execute(
            select(JournalDetail.journal_id, JournalDetail.new_value).where(
                JournalDetail.journal_id.in_([jid for jid, _uid in latest.values()]),
                JournalDetail.property == "attr",
                JournalDetail.prop_key == "status_id",
            )
        )
        moved_to = {int(r.journal_id): r.new_value for r in status_rows.all()}

    # Who each chip names: the author of the latest change, or of the issue when it has none.
    actor_of = {iid: latest[iid][1] if iid in latest else issue.author_id for iid, issue in shown.items()}
    actor_ids = {uid for uid in actor_of.values() if uid is not None and uid != reader.id}
    actors: dict[int, User] = {}
    if actor_ids:
        stmt = select(User).where(User.id.in_(actor_ids))
        visible = await visible_users_clause(session, reader)
        if visible is not None:
            stmt = stmt.where(visible)
        actors = {u.id: u for u in (await session.execute(stmt)).scalars()}
    automated_hidden: set[int] = set()
    if actor_ids - actors.keys():
        rows = await session.execute(
            select(User.id).where(
                User.id.in_(actor_ids - actors.keys()),
                or_(User.is_service_account.is_(True), User.login.startswith("$")),
            )
        )
        automated_hidden = {int(r[0]) for r in rows.all()}

    status_names = {str(s.id): s.name for s in statuses}
    chips: dict[int, ChangeChip] = {}
    for iid, issue in shown.items():
        actor_id = actor_of[iid]
        if actor_id == reader.id:
            continue
        name = _actor_name(actors.get(actor_id), actor_id in automated_hidden) if actor_id is not None else None
        key = issue.display_key
        if iid not in latest:
            chips[iid] = _chip("created", key, name, None)
            continue
        journal_id = latest[iid][0]
        if journal_id in moved_to:
            new_status = moved_to[journal_id]
            status = status_names.get(str(new_status or ""))
            if status is None and issue.status is not None:
                status = issue.status.name
            chips[iid] = _chip("moved", key, name, status)
        else:
            chips[iid] = _chip("updated", key, name, None)
    return chips
