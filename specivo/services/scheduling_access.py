"""Who may move what in a scheduling cascade, and what of its graph the caller may see.

:class:`Access` judges, per issue, whether the actor (and the person an
agent acts for) may see it and write its new dates. :func:`view_of` splits a
loaded graph into what the caller may see and what not, judged without the
hidden issues' dates or status (:mod:`specivo.services.scheduling_service`
explains what a preview shows of it).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError
from specivo.models.user import User
from specivo.schemas.issue import IssueUpdate
from specivo.services import acting_principal, agent_write_guard
from specivo.services.permission_service import Permission, check_permission
from specivo.services.scheduling_planner import Move, depending_on, reached

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.services.scheduling_service import Loaded

REASON_NOT_PERMITTED = "not_permitted"
REASON_WORKFLOW = "workflow_rule"

# ---------------------------------------------------------------------------
# Who may move what
# ---------------------------------------------------------------------------


HIDDEN = "hidden"


class Access:
    """Whether the actor (and the person an agent acts for) may see and edit each issue, cached per project."""

    def __init__(self, session: AsyncSession, actor: User) -> None:
        self.session = session
        self.actor = actor
        self.person: User | None = None
        self.person_inactive = False
        self._editable: dict[tuple[int, int], bool] = {}
        self._visible: dict[tuple[int, int], bool] = {}

    async def start(self) -> Access:
        principal = acting_principal.principal_for(self.actor.id)
        if principal is not None and principal.acts_for_someone_else:
            self.person = await self.session.get(User, principal.on_behalf_of_id)
            self.person_inactive = self.person is None or self.person.status != "active" or self.person.is_anonymous
        return self

    def _people(self) -> list[User]:
        return [self.actor] if self.person is None else [self.actor, self.person]

    async def sees(self, issue: Issue) -> bool:
        """Whether the actor, and the person acted for, may see *issue*."""
        for user in self._people():
            if not await self._user_sees(user, issue):
                return False
        return True

    async def actor_sees(self, issue: Issue) -> bool:
        """Whether the actor itself may see *issue* (the person acted for is not asked)."""
        return await self._user_sees(self.actor, issue)

    async def _user_sees(self, user: User, issue: Issue) -> bool:
        key = (user.id, issue.id)
        if key not in self._visible:
            from specivo.services.issue_service import IssueService

            self._visible[key] = await IssueService().is_visible(self.session, issue, user)
        return self._visible[key]

    async def actor_may_edit(self, project_id: int) -> bool:
        """Whether the actor itself holds ``edit_issues`` in *project_id*."""
        return await self._may_edit(self.actor, project_id)

    async def _may_edit(self, user: User, project_id: int) -> bool:
        key = (user.id, project_id)
        if key not in self._editable:
            self._editable[key] = await check_permission(user, project_id, Permission.EDIT_ISSUES, self.session)
        return self._editable[key]

    async def refusal(self, issue: Issue, move: Move) -> tuple[str, str | None] | None:
        """Why *move* may not be written (``hidden`` when not seen), or None."""
        if not await self.sees(issue):
            return HIDDEN, None
        if self.person_inactive:
            return acting_principal.CODE_INACTIVE, None
        if not await self._may_edit(self.actor, issue.project_id):
            return REASON_NOT_PERMITTED, None
        if self.person is not None and not await self._may_edit(self.person, issue.project_id):
            return acting_principal.CODE_NOT_PERMITTED, None
        return await self._field_rules(issue, move)

    async def _field_rules(self, issue: Issue, move: Move) -> tuple[str, str | None] | None:
        """Rule 9: the workflow field rules judge the date write as they judge any edit."""
        from specivo.services.issue_service import IssueService

        data = IssueUpdate(start_date=move.new_start, due_date=move.new_due, lock_version=issue.lock_version)
        try:
            await IssueService().workflow_service.validate_field_rules(
                self.session, issue, data, self.actor, issue.status_id
            )
        except AppError as exc:
            return REASON_WORKFLOW, exc.message
        if self.person is not None and not await agent_write_guard.workflow_allows(
            self.session, self.person, issue, data, issue.status_id
        ):
            # The person's rules are not shown: the same reason as any other refusal for them.
            return acting_principal.CODE_NOT_PERMITTED, None
        return None


@dataclass(frozen=True, slots=True)
class View:
    """What the caller may see of a loaded graph, judged without the hidden issues' dates or status.

    ``reached``: the issues a change of the requested ones can reach, a hidden
    issue counted as open. ``unsure``: the visible issues whose planned dates
    can depend on a hidden one. ``shown``: the visible issues the visible-only
    preview reads (reached through visible issues, with their parents,
    children and predecessors); the plan token covers these and nothing else,
    so whether a visible issue is linked to a hidden one never changes it.
    """

    visible: set[int]
    hidden: set[int]
    reached: set[int]
    unsure: set[int]
    shown: set[int]

    @property
    def hidden_affected(self) -> bool:
        return bool(self.reached & self.hidden)


async def view_of(access: Access, loaded: Loaded, requested: set[int]) -> View:
    visible = {issue_id for issue_id, issue in loaded.issues.items() if await access.sees(issue)}
    hidden = loaded.issues.keys() - visible
    # A hidden issue counts as open: whether it is closed must not show in what follows.
    nodes, links = loaded.nodes(open_ids=hidden), loaded.links()
    # Every issue open: a closed one passes no move on, but its dates are still read.
    unsure = depending_on(loaded.nodes(open_ids=set(loaded.issues)), links, hidden, requested) & visible
    return View(visible, hidden, reached(nodes, links, requested), unsure, _shown(loaded, visible, requested))


def _shown(loaded: Loaded, visible: set[int], requested: set[int]) -> set[int]:
    """The visible issues the visible-only plan can read (a superset: every issue counted as open)."""
    links = loaded.links(only=visible)
    near = reached(loaded.nodes(only=visible, open_ids=visible), links, requested & visible)
    parents = {parent for i in near if (parent := loaded.issues[i].parent_id) in visible and parent is not None}
    children = {i for i in visible if loaded.issues[i].parent_id in near}
    predecessors = {ln.predecessor_id for ln in links if ln.successor_id in near}
    return near | parents | children | predecessors
