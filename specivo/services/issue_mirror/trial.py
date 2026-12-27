"""Trying rules on an issue that is mirrored already ("Try with an issue"): which match, and what they would give.

Specivo never asks the forge and keeps none of its names. The link remembers
fingerprints of what the last delivery said (``applied.seen``), and the rules
are compared with those. Nothing is written.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration
from specivo.models.user import User
from specivo.models.version import Version
from specivo.schemas.repository import (
    IssueMirrorSettings,
    IssueMirrorTryIn,
    IssueMirrorTryOut,
    IssueMirrorTryRuleOut,
    IssueMirrorTryValueOut,
)
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import mapping, notes, targets
from specivo.services.issue_mirror.settings import mirror_settings
from specivo.services.issue_mirror.settings_checks import check_named_people


async def try_rules(
    session: AsyncSession, integration: RepositoryIntegration, project: Project, data: IssueMirrorTryIn, viewer: User
) -> IssueMirrorTryOut:
    """What the block sent, or the stored one, makes of the mirrored issue ``data.number``."""
    from specivo.services.repository_git_membership import git_role_id
    from specivo.services.repository_hooks import get_git_user

    block, stored = data.issue_mirror, mirror_settings(integration)
    if block is not None:
        # The answer says who can be assigned: only about people the viewer may name.
        await check_named_people(session, block, viewer, before=stored)
    else:
        block = stored or IssueMirrorSettings()
    link, issue = await _mirrored(session, integration, project, data.number, viewer)
    git = await get_git_user(session)
    picture = mapping.Picture.load((link.applied or {}).get(mirror_applied.SEEN))
    wanted = {*mirror_applied.MAPPED, mapping.TAG}
    # Outside the project while nothing is mirrored: judged as the member it becomes when mirroring is on.
    member = git if await git_role_id(session, project.id) is not None else None
    values = await targets.resolve(session, project, block, picture, member, wanted=wanted)
    return IssueMirrorTryOut(
        issue_key=issue.display_key,
        ref=notes.link_ref(link),
        unknown=[name for name in mapping.PARTS if name not in picture.known()],
        unsure=sorted(mapping.unsure(block, picture, mapping.decide(block, picture))),
        filtered=mapping.filtered(
            block.filters, picture.labels, is_bot=bool((link.applied or {}).get(mirror_applied.BOT))
        ),
        rules=_rules(block, picture, values),
        values=[
            IssueMirrorTryValueOut(
                field=name,
                value=value,
                rule=values.by_rule.get(name),
                allowed=await _may_give(session, issue, name, value, git),
                name=await _version_name(session, value) if name == mapping.VERSION else None,
            )
            for name, value in sorted(values.fields.items())
        ],
        tag_ids=sorted(values.tags or ()),
    )


async def _mirrored(
    session: AsyncSession, integration: RepositoryIntegration, project: Project, number: int, viewer: User
) -> tuple[MirroredIssue, Issue]:
    """The link of the repository's issue *number* and its Specivo issue, if *viewer* may see that; else 404."""
    from specivo.services.issue_service import IssueService

    row = (
        await session.execute(
            select(MirroredIssue, Issue)
            .join(Issue, Issue.id == MirroredIssue.issue_id)
            .where(
                MirroredIssue.integration_id == integration.id,
                MirroredIssue.external_number == number,
                Issue.project_id == project.id,
            )
            .order_by(MirroredIssue.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None or not await IssueService().is_visible(session, row[1], viewer):
        raise NotFoundError(_("No issue with this number from this repository is mirrored here."))
    return row[0], row[1]


def _rules(block: IssueMirrorSettings, picture: mapping.Picture, values: targets.Values) -> list[IssueMirrorTryRuleOut]:
    decided = mapping.decide(block, picture)
    deciding = {*decided.fields.values(), *decided.tags.values()}
    problems = {problem.rule: problem.code for problem in values.problems if problem.rule is not None}
    return [
        IssueMirrorTryRuleOut(
            index=index,
            matches=mapping.matches(rule, picture),
            applies=index in deciding and index not in problems,
            problem=problems.get(index),
        )
        for index, rule in enumerate(block.rules)
    ]


async def _may_give(session: AsyncSession, issue: Issue, field: str, value: int | None, git: User) -> bool:
    """Whether the workflow lets ``$git`` give *issue* the *value* in *field* now, asked as a delivery would.

    Judged with the Issue mirror role even while mirroring is off, when ``$git`` does not hold it.
    """
    from specivo.services.repository_git_membership import mirror_role_ids
    from specivo.services.workflow_service import WorkflowService, WorkflowWrite

    attribute = mirror_applied.MAPPED[field]
    if value == getattr(issue, attribute):
        return True
    status_id = value if field == mapping.STATUS and value is not None else issue.status_id
    try:
        write = WorkflowWrite(issue, {attribute: value}, status_id)
        await WorkflowService().check(session, write, git, role_ids=await mirror_role_ids(session, issue.project_id))
    except AppError as exc:
        if exc.status_code != 422:
            raise
        return False
    return True


async def _version_name(session: AsyncSession, version_id: int | None) -> str | None:
    version = await session.get(Version, version_id) if version_id is not None else None
    return version.name if version is not None else None
