"""A forge issue transferred to another repository gets a new id and number there.

GitHub sends ``transferred`` from the old repository and ``opened`` (naming
the old issue) from the new one, in any order and through different
integrations, each signed with its own secret. Only the old repository may
give its issue away, so ``transferred`` does the work; an ``opened`` that
comes first waits for it (:func:`wait_for_old_repository`). Nobody can confirm
the claim of the new repository when the old one is not followed any more, or
when its event never comes: then ``opened`` creates an issue of its own.

``transferred`` has two outcomes:

- **the link moves on** to the new id, repository and number, and a row
  without an issue keeps the old id (:func:`~.work.leave_behind`). When the new
  repository is connected to the same project the link is followed there
  (``linked``); else it is ``transferred`` until that repository is connected;
- **the link stays** and is marked ``transferred`` when the new place may not
  be named to the issue's readers: a repository that is not connected and not
  known to be public, or a private one while the issue is open to everybody.
  In the second case ``opened`` then creates a private issue of its own. The
  same when the new issue is mirrored already.

The Specivo issue is never moved, copied or deleted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from specivo.core.utils import utcnow
from specivo.hooks.providers import ForgeIssueRef
from specivo.models.issue import Issue
from specivo.models.issue_mirror import LINK_ISSUE_DELETED, LINK_LINKED, LINK_TRANSFERRED, MirroredIssue
from specivo.models.project import Project
from specivo.models.repository import DELIVERY_IGNORED, RepositoryIntegration
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import interim, notes
from specivo.services.issue_mirror.intake import ACTION_TRANSFERRED
from specivo.services.issue_mirror.settings import mirroring_enabled
from specivo.services.issue_mirror.text import issue_url, mirror_host
from specivo.services.issue_mirror.updates import (
    REASON_ISSUE_DELETED,
    REASON_UNCHANGED,
    REASON_UPDATED,
    comment,
    done,
    moved_away,
    take_newest,
)
from specivo.services.issue_mirror.work import (
    FoundLink,
    MirrorWork,
    busy,
    find_link,
    find_mark,
    free_id,
    is_marker,
    leave_behind,
    lock_issue,
    mark,
    may_change,
    set_source_ref,
    waiting_delivery,
)
from specivo.services.repository_delivery_result import ProcessResult
from specivo.services.repository_delivery_retry import REASON_REPOSITORY_UNCLEAR, DeliveryDeferred

REASON_WAITS_FOR_TRANSFER = "waits_for_transfer"
#: How long an ``opened`` event by transfer waits for the old repository's event, and how often it looks.
_CONFIRM_WITHIN = timedelta(hours=1)
_CONFIRM_RETRY = timedelta(minutes=1)
#: The same while that event has arrived and waits itself, for the hourly limit for one.
_CONFIRM_AT_MOST = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class _Connected:
    """The integration found; *unclear* when the name and the id lead to two different ones."""

    integration: RepositoryIntegration | None
    unclear: bool = False


async def follow_event(work: MirrorWork, found: FoundLink) -> ProcessResult:
    """The ``transferred`` event of the old repository, for the locked link of the old issue."""
    if _is_gone(found.link):
        return done(f"The transfer of {work.ref} is already known.", REASON_UNCHANGED)
    issue = await lock_issue(work.session, found.link)
    if issue is not None and not work.owns(issue):
        return moved_away(work)
    target = work.event.moved_to
    connected = await _connected(work, target) if target is not None else _Connected(None)
    if connected.unclear:
        return ProcessResult(
            DELIVERY_IGNORED,
            f"{work.ref} was transferred, but the name and the id of its new repository belong to two connections "
            "of this project. Nothing was changed.",
            reason=REASON_REPOSITORY_UNCLEAR,
            clear_payload=True,
        )
    # The last word of the old repository: a change before the transfer that arrives later no longer counts.
    result = await take_newest(work, found.link) if issue is not None else done("", REASON_UPDATED)
    moved = await _follow(work, found.link, issue, target, connected.integration)
    outcome = "its link moved along" if moved else "the new repository is not followed here"
    result.detail, result.reason = f"{work.ref} was transferred; {outcome}.", REASON_UPDATED
    return result


async def wait_for_old_repository(work: MirrorWork) -> ProcessResult | None:
    """Give an ``opened`` event by transfer back until the old repository's own event moved the link here.

    None when there is nothing to wait for: the new issue has a link, or one
    of its own has to be created (module docstring). An issue that was deleted
    in Specivo does not come back: then the event is done. That needs no
    confirmation, since a false claim only costs the claimant its own issue.
    """
    origin = work.event.moved_from
    if origin is None or await find_link(work, work.event.external_id) is not None:
        return None
    found = await _link_of(work, origin)
    if found is not None and found.link.link_state == LINK_ISSUE_DELETED and _is_about(found.link, origin):
        return await _stays_deleted(work)
    owner = await _owner(work, found, origin) if found is not None else (await _connected(work, origin)).integration
    if owner is None or owner.id == work.integration.id or not mirroring_enabled(owner):
        return None
    ended = await find_mark(work, owner, origin.external_id) if found is None else None
    if ended is not None:
        # The old repository has said all it will say about it.
        return await _stays_deleted(work) if ended == LINK_ISSUE_DELETED else None
    age = utcnow() - work.received_at
    if age > _CONFIRM_WITHIN and (
        age > _CONFIRM_AT_MOST
        or await waiting_delivery(work.session, owner.id, ACTION_TRANSFERRED, origin.external_id) is None
    ):
        return None
    raise DeliveryDeferred(
        utcnow() + _CONFIRM_RETRY,
        f"{work.ref} waits for the transfer event of its old repository.",
        reason=REASON_WAITS_FOR_TRANSFER,
    )


async def _link_of(work: MirrorWork, origin: ForgeIssueRef) -> FoundLink | None:
    """The link of the old issue; not a marker this integration set, which says nothing about another repository."""
    found = await find_link(work, origin.external_id)
    return None if found is None or is_marker(found.link) else found


async def _stays_deleted(work: MirrorWork) -> ProcessResult:
    """The issue was deleted in Specivo under its old id: it does not come back under the new one."""
    await mark(work, LINK_ISSUE_DELETED)
    return done(
        f"{work.ref} was mirrored before and its issue was deleted; it is not created again.", REASON_ISSUE_DELETED
    )


def _is_about(link: MirroredIssue, origin: ForgeIssueRef) -> bool:
    return None in (origin.repo_id, link.external_repo_id) or origin.repo_id == link.external_repo_id


async def _owner(work: MirrorWork, found: FoundLink, origin: ForgeIssueRef) -> RepositoryIntegration | None:
    """The integration that can confirm the transfer of the found *origin*; None when it did, or nobody can."""
    link = found.link
    if not found.direct or _is_gone(link) or not _is_about(link, origin):
        return None
    issue = await lock_issue(work.session, link)
    if issue is not None and not work.owns(issue):
        return None
    if link.integration_id is not None and link.link_state != LINK_TRANSFERRED:
        follower = await work.session.get(RepositoryIntegration, link.integration_id)
        return follower if follower is not None and may_change(follower, link) else None
    # Nobody follows it where it is: the repository may be connected since.
    here = ForgeIssueRef(
        external_id=link.external_id,
        number=link.external_number,
        repo_full_name=link.repo_full_name,
        repo_id=link.external_repo_id,
        repo_private=None,
    )
    return (await _connected(work, here)).integration


async def settle_unknown(work: MirrorWork, *, creates: bool) -> bool:
    """For a ``transferred`` event of an unknown issue: True when nothing has to be created for it.

    That is when the new issue is mirrored already (or gone already, as its
    own repository said), or, for an event that does not create issues, will
    be by the new repository's own events. A mark under the old id says so to
    the events that still come.
    """
    target = work.event.moved_to
    if target is None:
        return False
    if await find_link(work, target.external_id) is None:
        follower = (await _connected(work, target)).integration
        if follower is None or follower.id == work.integration.id or not mirroring_enabled(follower):
            return False
        if creates and await find_mark(work, follower, target.external_id) is None:
            return False
    await mark(work, LINK_TRANSFERRED)
    return True


def _is_gone(link: MirroredIssue) -> bool:
    return bool((link.applied or {}).get(mirror_applied.GONE))


async def _connected(work: MirrorWork, repository: ForgeIssueRef) -> _Connected:
    """The integration of the project a manager connected for the repository *repository* names.

    Its name decides; the ids only rule out (``work`` module docstring).
    """
    if repository.repo_full_name is None:
        return _Connected(None)
    rows = await work.session.scalars(
        select(RepositoryIntegration)
        .where(
            RepositoryIntegration.project_id == work.integration.project_id,
            RepositoryIntegration.provider == work.integration.provider,
        )
        .order_by(RepositoryIntegration.id)
    )
    name, repo_id = repository.repo_full_name.lower(), repository.repo_id
    candidates = [row for row in rows if mirror_host(row.provider, row.repo_url) == work.host]
    named = next((row for row in candidates if row.repo_full_name.lower() == name), None)
    if named is None or repo_id is None or named.external_repo_id == repo_id:
        return _Connected(named)
    if any(row.external_repo_id == repo_id for row in candidates):
        return _Connected(None, unclear=True)
    return _Connected(named if named.external_repo_id is None else None)


async def _follow(
    work: MirrorWork,
    link: MirroredIssue,
    issue: Issue | None,
    target: ForgeIssueRef | None,
    integration: RepositoryIntegration | None,
) -> bool:
    """Move *link* of the locked *issue* to *target*, or mark it as gone (module docstring); whether it moved."""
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
    if not await free_id(work, target.external_id, integration):
        return False
    name = integration.current_repo_name if integration is not None else target.repo_full_name
    # Comments older than this were written in the old repository (``comments``).
    # Not later than now: a time in the future would keep the new repository's comments out.
    moved_at = min(work.event.updated_at or work.received_at, work.received_at)
    link.applied = {**(link.applied or {}), mirror_applied.MOVED_AT: moved_at.isoformat()}
    link.external_id = target.external_id
    link.external_number = target.number
    link.repo_full_name = name or link.repo_full_name
    link.external_repo_id = (integration.external_repo_id if integration is not None else None) or target.repo_id
    # Without a connection nobody follows it, the old repository least of all, until a manager connects the new one.
    link.integration_id = integration.id if integration is not None else None
    if link.issue_id is not None:
        link.external_url = issue_url(link.host, link.repo_full_name, target.number)
        link.link_state = LINK_LINKED if integration is not None else LINK_TRANSFERRED
    try:
        async with work.session.begin_nested():
            await work.session.flush()
    except IntegrityError as exc:
        raise busy("The transferred issue is being mirrored by another delivery") from exc
    await leave_behind(work, moved_to=link.id)
    return True
