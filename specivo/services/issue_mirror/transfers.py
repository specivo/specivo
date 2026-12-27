"""A forge issue transferred to another repository gets a new id and number there.

GitHub sends ``transferred`` from the old repository and ``opened`` (naming
the old issue) from the new one, in any order and through different
integrations. Whichever comes first does the work, the other finds it done:

- **the link moves on** to the new id, repository and number, and a row
  without an issue keeps the old id (:func:`~.work.leave_behind`). When the new
  repository is connected to the same project the link is followed there
  (``linked``); else it is ``transferred`` until that repository is connected;
- **the link stays** and is marked ``transferred`` when the new place may not
  be named to the issue's readers: a repository that is not connected and not
  known to be public, or a private one while the issue is open to everybody.
  In the second case ``opened`` then creates a private issue of its own.

The Specivo issue is never moved, copied or deleted.
"""

from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from specivo.hooks.providers import ForgeIssueRef
from specivo.models.issue import Issue
from specivo.models.issue_mirror import LINK_LINKED, LINK_TRANSFERRED, MirroredIssue
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import interim, notes
from specivo.services.issue_mirror.text import issue_url, mirror_host
from specivo.services.issue_mirror.updates import (
    REASON_ISSUE_DELETED,
    REASON_UNCHANGED,
    REASON_UPDATED,
    adopt,
    comment,
    done,
)
from specivo.services.issue_mirror.work import (
    FoundLink,
    MirrorWork,
    busy,
    find_link,
    leave_behind,
    lock_issue,
    set_source_ref,
)
from specivo.services.repository_delivery_result import ProcessResult


async def follow_event(work: MirrorWork, found: FoundLink) -> ProcessResult:
    """The ``transferred`` event of the old repository, for the locked link of the old issue."""
    gone = bool((found.link.applied or {}).get(mirror_applied.GONE))
    if not found.direct or gone:
        return done(f"The transfer of {work.ref} is already known.", REASON_UNCHANGED)
    target = work.event.moved_to
    integration = await _connected(work, target) if target is not None else None
    if await _follow(work, found.link, target, integration):
        return done(f"{work.ref} was transferred; its link moved along.", REASON_UPDATED)
    return done(f"{work.ref} was transferred to a repository that is not followed here.", REASON_UPDATED)


async def opened_by_transfer(work: MirrorWork) -> ProcessResult | None:
    """The ``opened`` event of the new repository: move the link of the old issue here.

    None when an issue has to be created: the old one was never mirrored into
    this project, or its issue may not show the new place.
    """
    origin = work.event.moved_from
    if origin is None:
        return None
    found = await find_link(work, origin.external_id, origin.repo_id)
    if found is None or found.foreign or (found.link.applied or {}).get(mirror_applied.GONE):
        return None
    if found.link.external_id != work.event.external_id:
        if not found.direct:
            # It went further since: this event is about a place it already left.
            return done(f"{work.ref} is already mirrored.", REASON_UNCHANGED)
        here = ForgeIssueRef(
            external_id=work.event.external_id,
            number=work.event.number,
            repo_full_name=work.integration.repo_full_name,
            repo_id=work.event.repo_id,
            repo_private=work.repository_private,
        )
        if not await _follow(work, found.link, here, work.integration):
            return None
    await adopt(work, found.link)
    await work.session.flush()
    if found.link.issue_id is None:
        return done(f"{work.ref} was transferred here; its issue was deleted before.", REASON_ISSUE_DELETED)
    return done(f"{work.ref} was transferred here; its link moved along.", REASON_UPDATED)


async def remember_origin(work: MirrorWork, link_id: int) -> None:
    """After an ``opened`` by transfer created an issue: the old forge id leads to it too."""
    origin = work.event.moved_from
    if origin is None:
        return
    link = await work.session.get(MirroredIssue, link_id, populate_existing=True)
    if link is None or await leave_behind(work, origin.external_id, origin.number, link, repo_id=origin.repo_id):
        return
    found = await find_link(work, origin.external_id, origin.repo_id)
    if found is None or found.foreign or found.link.id == link_id:
        return
    if not (found.link.applied or {}).get(mirror_applied.GONE):
        # The old issue was mirrored while this one was created: start over and move that link instead.
        raise busy("The transferred issue is being mirrored by another delivery")


async def already_there(work: MirrorWork) -> bool:
    """For a ``transferred`` event of an unknown issue: the new one is mirrored, and now knows its old id."""
    target = work.event.moved_to
    found = await find_link(work, target.external_id, target.repo_id) if target is not None else None
    if found is None or found.foreign:
        return False
    await leave_behind(work, work.event.external_id, work.event.number, found.link, repo_id=work.event.repo_id)
    return True


async def _connected(work: MirrorWork, target: ForgeIssueRef) -> RepositoryIntegration | None:
    """The integration of the project that follows *target*'s repository, by its forge id, else by its name."""
    same = []
    if target.repo_id is not None:
        same.append(RepositoryIntegration.external_repo_id == target.repo_id)
    if target.repo_full_name is not None:
        same.append(func.lower(RepositoryIntegration.repo_full_name) == target.repo_full_name.lower())
    if not same:
        return None
    rows = await work.session.scalars(
        select(RepositoryIntegration)
        .where(
            RepositoryIntegration.project_id == work.integration.project_id,
            RepositoryIntegration.provider == work.integration.provider,
            or_(*same),
        )
        .order_by(RepositoryIntegration.id)
    )
    candidates = [row for row in rows if mirror_host(row.provider, row.repo_url) == work.host]
    by_id = [row for row in candidates if target.repo_id is not None and row.external_repo_id == target.repo_id]
    # A name match whose known id is another one is another repository that took the name.
    by_name = [row for row in candidates if row.external_repo_id is None or target.repo_id is None]
    return next(iter([*by_id, *by_name]), None)


async def _follow(
    work: MirrorWork, link: MirroredIssue, target: ForgeIssueRef | None, integration: RepositoryIntegration | None
) -> bool:
    """Move *link* to *target*, or mark it as gone (module docstring); whether it moved."""
    issue = await lock_issue(work.session, link)
    old_ref = notes.link_ref(link)
    if (
        target is not None
        and await _may_name(work, issue, target, integration)
        and await _move(work, link, target, integration)
    ):
        if issue is not None:
            await set_source_ref(work.session, issue.id, link.provider, notes.link_ref(link))
            await comment(work, issue, notes.moved_note(link, old_ref))
        return True
    link.applied = {**(link.applied or {}), mirror_applied.GONE: True}
    if issue is not None:
        link.link_state = LINK_TRANSFERRED
        await comment(work, issue, notes.gone_note(link))
    await work.session.flush()
    return False


async def _may_name(
    work: MirrorWork, issue: Issue | None, target: ForgeIssueRef, integration: RepositoryIntegration | None
) -> bool:
    """Whether the issue's readers may learn where the forge issue went."""
    if integration is None and target.repo_full_name is None:
        return False
    if issue is None:
        return True
    private = target.repo_private
    if integration is None:
        return private is False
    if private is None:
        private = integration.external_repo_private
    if issue.is_private or private is False:
        return True
    project = await work.session.get(Project, issue.project_id)
    return project is not None and not interim.forced_private(
        # Not known counts as private.
        repository_private=True,
        project_public=bool(project.is_public),
    )


async def _move(
    work: MirrorWork, link: MirroredIssue, target: ForgeIssueRef, integration: RepositoryIntegration | None
) -> bool:
    """Give *link* the new id and address and leave a row under the old id; False when the new id has a row."""
    taken = await work.session.scalar(
        select(MirroredIssue.id).where(
            MirroredIssue.project_id == link.project_id,
            MirroredIssue.provider == link.provider,
            MirroredIssue.host == link.host,
            MirroredIssue.external_id == target.external_id,
        )
    )
    if taken is not None:
        return False
    old_id, old_number, old_repo_id = link.external_id, link.external_number, link.external_repo_id
    name = integration.repo_full_name if integration is not None else target.repo_full_name
    link.external_id = target.external_id
    link.external_number = target.number
    link.repo_full_name = name or link.repo_full_name
    link.external_repo_id = target.repo_id
    if integration is not None:
        link.integration_id = integration.id
    if link.issue_id is not None:
        link.external_url = issue_url(link.host, link.repo_full_name, target.number)
        link.link_state = LINK_LINKED if integration is not None else LINK_TRANSFERRED
    try:
        async with work.session.begin_nested():
            await work.session.flush()
    except IntegrityError as exc:
        raise busy("The transferred issue is being mirrored by another delivery") from exc
    await leave_behind(work, old_id, old_number, link, repo_id=old_repo_id)
    return True
