"""Notification recipients: an agent working for a person hears only about issues the person may see too.

``IssueService.users_who_can_view`` resolves every candidate's roles at once.
For a service account with ``works_for_id`` it then asks the same question
for the person, as ``issue_read_rule`` binds every read: the agent keeps an
issue only when the person, active and real, sees it as well. As in
``issue_read_rule.for_both``, the agent's own issues (assigned to it, or
authored by it for this person) count as the person's own there. The persons
are resolved in one more batch, by roles only (a person is never narrowed
again), so the number of queries stays constant.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection

from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.services.issue_ownership import owns_issue

Pair = tuple[int, int]
#: Resolves pairs by roles; the second argument lists the pairs whose issue counts as the user's own.
Resolver = Callable[[list[tuple[Issue, int]], Collection[Pair]], Awaitable[tuple[dict[int, User], set[Pair]]]]


async def narrow_agents(
    pairs: list[tuple[Issue, int]], users: dict[int, User], visible: set[Pair], resolve: Resolver
) -> set[Pair]:
    """*visible* without the agents' pairs whose person does not see the issue (*resolve*: by roles)."""
    persons = {
        uid: user.works_for_id
        for uid, user in users.items()
        if user.is_service_account and user.works_for_id is not None
    }
    agent_pairs = [(issue, uid) for issue, uid in pairs if uid in persons and (issue.id, uid) in visible]
    if not agent_pairs:
        return visible
    asked = [(issue, persons[uid]) for issue, uid in agent_pairs]
    owned = {(issue.id, persons[uid]) for issue, uid in agent_pairs if owns_issue(users[uid], issue)}
    person_users, person_visible = await resolve(asked, owned)

    def person_sees(issue_id: int, uid: int) -> bool:
        person = person_users.get(persons[uid])
        return person is not None and not person.is_system_principal and (issue_id, person.id) in person_visible

    return {(issue_id, uid) for issue_id, uid in visible if uid not in persons or person_sees(issue_id, uid)}
