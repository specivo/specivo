"""What the fields and tags that rules decide are set to, with the targets that can be used now.

:func:`.mapping.decide` picks the rules; here their targets are looked up. A
target that was deleted, or that cannot be used any more, gives way to the
field's default, and the delivery log names the rule (:class:`Problem`). The
same check (:func:`refusals`) runs when the rules are saved.

The version is found by the milestone's name among the project's own open
versions. Nothing is ever created for a name from the forge.
"""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.project import Project
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.models.version import Version
from specivo.schemas.repository import IssueMirrorRule, IssueMirrorSettings
from specivo.services.issue_mirror import mapping
from specivo.services.repository_delivery_retry import REASON_TRACKER_REQUIRES_METADATA

#: Why a rule's target cannot be used: ``details.reason`` of a refused save, and in the delivery log.
REASON_UNKNOWN_TARGET = "unknown_target"
REASON_NO_DEFAULT_STATUS = "tracker_without_default_status"
REASON_NOT_ASSIGNABLE = "not_assignable"
#: Only in the delivery log: about the defaults and the milestone, not about a rule.
_DEFAULT_ASSIGNEE = "default_assignee"
_NO_VERSION = "no_version"

_WHY = {
    REASON_UNKNOWN_TARGET: "does not exist any more",
    REASON_NO_DEFAULT_STATUS: "has no default status",
    REASON_TRACKER_REQUIRES_METADATA: "requires metadata that mirrored issues do not have",
    REASON_NOT_ASSIGNABLE: "cannot be assigned issues here",
}
_INSTEAD = {mapping.TAG: "it was left out", mapping.STATUS: "the status was not changed"}


@dataclass(frozen=True, slots=True)
class Problem:
    """Something the delivery log says about a value; in Specivo's own words, with nothing from the forge."""

    code: str
    rule: int | None = None
    target: str = ""

    def __str__(self) -> str:
        if self.rule is not None:
            instead = _INSTEAD.get(self.target, "the default was used")
            return f"The {self.target} of rule {self.rule + 1} {_WHY[self.code]}, so {instead}."
        if self.code == _NO_VERSION:
            return "The project has no open version with the milestone's name."
        return "The default assignee can no longer be assigned issues here, so it was left unassigned."


@dataclass(frozen=True, slots=True)
class Values:
    """What the issue is to get: field to id (None empties it), and the tags of the rules (None: not looked at).

    ``by_rule`` maps the fields the forge decides to the rule that does (None
    for the version, which goes by the milestone); the others get their default.
    """

    fields: dict[str, int | None]
    by_rule: dict[str, int | None]
    tags: frozenset[int] | None = None
    problems: tuple[Problem, ...] = ()


NOTHING = Values({}, {})


async def refusals(
    session: AsyncSession, project: Project, rules: Mapping[int, IssueMirrorRule], git: User | None
) -> dict[int, str]:
    """Which of *rules* (by their place in the list) name a target that cannot be used in *project*, and why."""
    ids: dict[str, set[int]] = {}
    for rule in rules.values():
        ids.setdefault(rule.target, set()).add(rule.target_id)
    refused: dict[str, dict[int, str]] = {}
    for target, wanted in ids.items():
        refused[target] = await _refused_ids(session, project, target, wanted, git)
    return {
        index: refused[rule.target][rule.target_id]
        for index, rule in rules.items()
        if rule.target_id in refused[rule.target]
    }


async def _refused_ids(
    session: AsyncSession, project: Project, target: str, ids: set[int], git: User | None
) -> dict[int, str]:
    if target == mapping.TRACKER:
        return await _refused_trackers(session, project, ids)
    if target == mapping.ASSIGNEE:
        return dict.fromkeys(ids - await _assignable(session, project, ids, git), REASON_NOT_ASSIGNABLE)
    known = {
        mapping.PRIORITY: select(IssuePriority.id).where(IssuePriority.active.is_(True), IssuePriority.id.in_(ids)),
        mapping.STATUS: select(IssueStatus.id).where(IssueStatus.id.in_(ids)),
        mapping.TAG: select(Tag.id).where(Tag.project_id == project.id, Tag.id.in_(ids)),
    }[target]
    return dict.fromkeys(ids - set(await session.scalars(known)), REASON_UNKNOWN_TARGET)


async def _assignable(session: AsyncSession, project: Project, ids: set[int], git: User | None) -> set[int]:
    from specivo.services.issue_assignees import assignable_ids, previewed_assignable_ids

    if git is None:
        return await previewed_assignable_ids(session, project, ids)
    return await assignable_ids(session, project, ids, git)


async def _refused_trackers(session: AsyncSession, project: Project, ids: set[int]) -> dict[int, str]:
    from specivo.services.issue_mirror.settings import required_metadata_keys

    rows = await session.execute(select(Tracker.id, Tracker.default_status_id).where(Tracker.id.in_(ids)))
    default_status = {row.id: row.default_status_id for row in rows}
    refused = {}
    for tracker_id in ids:
        if tracker_id not in default_status:
            refused[tracker_id] = REASON_UNKNOWN_TARGET
        elif default_status[tracker_id] is None:
            refused[tracker_id] = REASON_NO_DEFAULT_STATUS
        elif await required_metadata_keys(session, project.id, tracker_id):
            refused[tracker_id] = REASON_TRACKER_REQUIRES_METADATA
    return refused


async def resolve(
    session: AsyncSession,
    project: Project,
    block: IssueMirrorSettings,
    picture: mapping.Picture,
    git: User | None,
    *,
    wanted: Set[str],
) -> Values:
    """The values of the *wanted* fields (:mod:`.mapping` names, ``tag`` for the tags) for an issue like *picture*.

    *git* None judges for a ``$git`` that is no member yet (a trial before
    mirroring is on). A field no rule decides gets its default. The status has
    none: it is only in the answer when a rule sets it.
    """
    decided = mapping.decide(block, picture)
    chosen = {field: index for field, index in decided.fields.items() if field in wanted and index is not None}
    tags = decided.tags if mapping.TAG in wanted else {}
    asked = {index: block.rules[index] for index in (*chosen.values(), *tags.values())}
    refused = await refusals(session, project, asked, git) if asked else {}
    problems = [Problem(code, index, asked[index].target) for index, code in sorted(refused.items())]

    by_rule: dict[str, int | None] = {field: index for field, index in chosen.items() if index not in refused}
    values: dict[str, int | None] = {
        field: block.rules[index].target_id for field, index in chosen.items() if index not in refused
    }
    if mapping.VERSION in wanted and decided.milestone and picture.milestone is not None:
        values[mapping.VERSION] = await _version_named(session, project, picture.milestone)
        if values[mapping.VERSION] is not None:
            by_rule[mapping.VERSION] = None
        elif picture.milestone:
            problems.append(Problem(_NO_VERSION))
    # Without rules a new issue gets its priority from the issue service, and a later change leaves it alone.
    defaults = {mapping.TRACKER, mapping.ASSIGNEE, *(decided.fields.keys() - {mapping.STATUS})}
    for field in (wanted & defaults) - values.keys():
        values[field] = await _default(session, project, block, field, git)
        if field == mapping.ASSIGNEE and values[field] is None and block.assignee_id is not None:
            problems.append(Problem(_DEFAULT_ASSIGNEE))
    return Values(
        values,
        by_rule,
        frozenset(tag for tag, index in tags.items() if index not in refused) if mapping.TAG in wanted else None,
        tuple(problems),
    )


async def _default(
    session: AsyncSession, project: Project, block: IssueMirrorSettings, field: str, git: User | None
) -> int | None:
    """What an issue gets in *field* without a rule."""
    from specivo.services.issue_priorities import default_priority_id

    if field == mapping.TRACKER:
        return block.tracker_id
    if field == mapping.PRIORITY:
        return await default_priority_id(session)
    person = block.assignee_id
    return person if person is not None and await _assignable(session, project, {person}, git) else None


async def _version_named(session: AsyncSession, project: Project, milestone: frozenset[str]) -> int | None:
    """The project's own open version with the milestone's name, the oldest of several; None without one."""
    if not milestone:
        return None
    rows = await session.execute(
        select(Version.id, Version.name)
        .where(Version.project_id == project.id, Version.status == "open")
        .order_by(Version.id)
    )
    return next((row.id for row in rows if mapping.name_key(row.name) in milestone), None)
