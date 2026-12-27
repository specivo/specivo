"""Later changes of a mirrored forge issue: edited, closed, reopened, deleted (transfers: :mod:`.transfers`).

The link row is locked first, then the issue. What an event may do:

- **An older event does nothing.** Its ``updated_at`` is compared with the
  link's ``provider_updated_at``. A newer one is a full picture of the forge
  issue, so its title, body and state count whatever its action is: events in
  any order end in the same state. GitHub's times have whole seconds; of an
  event of the same second only what its action names counts (an edit whose
  text before is the latest one known, a close, a reopening). A close and a
  reopening within one second are the exception: the one that arrives last wins.
- **A field changed in Specivo is kept.** The title and body replace the
  issue's only while the issue still holds what was last taken from the forge
  (:mod:`.applied`); else the link remembers that they differ.
- **Text from a private repository stays out of a public issue**: it is kept
  back like a field changed in Specivo.
- **Closing and reopening add a comment.** The Specivo status never changes.
- **People are told of a limited number of these an hour** (:mod:`.quiet`).
- **Deletion marks the link** and adds a comment; the Specivo issue stays, and
  no later event changes it (:func:`_too_late`).
  Of an issue never mirrored only the forge id is kept (:func:`~.work.mark`).

Edits go through ``IssueService`` as ``$git``, with the same text treatment
as a new issue (:mod:`.text`), and mention nobody.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select

from specivo.core.constants import GIT_LOGIN
from specivo.core.exceptions import ValidationError
from specivo.models.issue import Issue
from specivo.models.issue_mirror import LINK_DELETED_ON_FORGE, LINK_LINKED, LINK_TRANSFERRED, MirroredIssue
from specivo.models.journal import JOURNAL_SOURCE_FORGE, Journal, JournalDetail
from specivo.models.project import Project
from specivo.models.repository import DELIVERY_IGNORED, DELIVERY_PROCESSED, RepositoryIntegration
from specivo.models.user import User
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import deletions, intake, interim, notes, quiet
from specivo.services.issue_mirror.text import issue_url
from specivo.services.issue_mirror.work import (
    FoundLink,
    MirrorWork,
    git_and_project,
    is_marker,
    lock_issue,
    mark_of,
    open_to_everybody,
    set_source_ref,
)
from specivo.services.repository_delivery_result import ProcessResult

logger = logging.getLogger(__name__)

REASON_UPDATED = "updated"
REASON_UNCHANGED = "unchanged"
REASON_OLDER_EVENT = "older_event"
REASON_KEPT = "changed_in_specivo"
REASON_ISSUE_DELETED = "issue_deleted"
REASON_ISSUE_MOVED = "issue_moved"

_STATES = (notes.STATE_OPEN, notes.STATE_CLOSED)


def done(detail: str, reason: str) -> ProcessResult:
    """A finished delivery: its payload is dropped."""
    return ProcessResult(DELIVERY_PROCESSED, detail, reason=reason, clear_payload=True)


def without_issue(work: MirrorWork, link: MirroredIssue) -> ProcessResult:
    """The answer when the link has no issue: transferred away, or deleted on the forge first, or deleted here."""
    mark = mark_of(work.integration, link)
    if mark == LINK_TRANSFERRED or (link.applied or {}).get(mirror_applied.GONE):
        return done(f"{work.ref} was transferred to another repository.", REASON_UNCHANGED)
    if mark == LINK_DELETED_ON_FORGE:
        return deleted_before(work)
    return done(
        f"{work.ref} was mirrored before and its issue was deleted; it is not created again.", REASON_ISSUE_DELETED
    )


def deleted_before(work: MirrorWork) -> ProcessResult:
    return done(f"{work.ref} was deleted on the forge before it was mirrored.", REASON_UNCHANGED)


def not_ours(work: MirrorWork) -> ProcessResult:
    return ProcessResult(
        DELIVERY_IGNORED,
        f"{work.ref} names an issue that belongs to another repository.",
        reason=intake.REASON_OTHER_REPOSITORY,
        clear_payload=True,
    )


def moved_away(work: MirrorWork) -> ProcessResult:
    """The answer when the issue is in another project now, where nobody turned mirroring on: nothing is written."""
    return done(f"The issue of {work.ref} was moved to another project; it is not changed there.", REASON_ISSUE_MOVED)


def no_say(work: MirrorWork, found: FoundLink) -> ProcessResult | None:
    """The answer to a delivery whose integration has no say in the link; None when it has."""
    if found.foreign:
        return not_ours(work)
    if not found.direct:
        return done(f"{work.ref} was transferred before; its old repository changes nothing.", REASON_UNCHANGED)
    return None


async def apply_change(work: MirrorWork, found: FoundLink) -> ProcessResult:
    """Apply an event that is not ``opened`` to its locked link and issue (module docstring)."""
    from specivo.services.issue_mirror import transfers

    if (refused := no_say(work, found)) is not None:
        return refused
    if is_marker(found.link):
        return without_issue(work, found.link)
    if work.event.action == intake.ACTION_TRANSFERRED:
        return await transfers.follow_event(work, found)
    if found.link.issue_id is None:
        return without_issue(work, found.link)
    await adopt(work, found.link)
    if work.event.action == intake.ACTION_DELETED:
        return await _deleted(work, found.link)
    return await take_newest(work, found.link)


async def adopt(work: MirrorWork, link: MirroredIssue) -> None:
    """Let the integration follow *link* when nobody does, and give the link its repository's name.

    Nobody does after the repository was disconnected and connected again, or
    when the repository the issue was transferred to is connected now. The
    name can be behind when the link was created while a rename was running.
    An event that names an id the issue had before a transfer changes nothing. The new name of a
    private repository stays off an issue that is open to everybody.
    """
    integration = work.integration
    if link.external_id != work.event.external_id:
        return
    gone = bool((link.applied or {}).get(mirror_applied.GONE))
    arrived = link.link_state == LINK_TRANSFERRED and not gone
    if link.integration_id is not None and not arrived:
        if link.integration_id != integration.id or _same_name(link, integration):
            return
        # Either side may be the old name: this worker may have read the integration before the rename.
        await work.session.refresh(integration)
    issue = await lock_issue(work.session, link)
    if issue is not None and not work.owns(issue):
        return
    link.integration_id = integration.id
    link.external_repo_id = integration.external_repo_id or link.external_repo_id
    if arrived:
        link.link_state = LINK_LINKED
    if not _same_name(link, integration):
        await _take_name(work, link)


async def _take_name(work: MirrorWork, link: MirroredIssue) -> None:
    """Give *link* the integration's repository name; not a private one on an issue open to everybody."""
    if work.repository_private and await work.session.scalar(select(open_to_everybody(link.issue_id))):
        return
    link.repo_full_name = work.integration.current_repo_name
    if link.issue_id is not None:
        link.external_url = issue_url(link.host, link.repo_full_name, link.external_number)
        await set_source_ref(work.session, link.issue_id, link.provider, notes.link_ref(link))


def _same_name(link: MirroredIssue, integration: RepositoryIntegration) -> bool:
    return link.repo_full_name.lower() == integration.current_repo_name.lower()


async def _deleted(work: MirrorWork, link: MirroredIssue) -> ProcessResult:
    # A transferred issue is gone from its old repository; that is not a deletion.
    if link.link_state in (LINK_DELETED_ON_FORGE, LINK_TRANSFERRED):
        await work.session.flush()
        return done(f"{work.ref} is already marked as gone.", REASON_UNCHANGED)
    issue = await lock_issue(work.session, link)
    if issue is None:  # pragma: no cover - the locked link names it
        return without_issue(work, link)
    if not work.owns(issue):
        return moved_away(work)
    link.link_state = LINK_DELETED_ON_FORGE
    await comment(work, issue, notes.deleted_note(link))
    return done(f"{work.ref} was deleted on the forge; the issue stays.", REASON_UPDATED)


async def _too_late(work: MirrorWork, link: MirroredIssue) -> ProcessResult | None:
    """The answer to an event older than what the link knows, or that arrives after the issue's deletion or transfer.

    What arrives after a deletion was meant to be gone. A transfer whose new
    place is not followed was the old repository's last word, and hides the
    mark of a deletion. That is asked with the
    link locked, so a deletion is either told or marked.
    """
    event, known = work.event, link.provider_updated_at
    if event.updated_at is None or (known is not None and event.updated_at < known):
        await work.session.flush()
        return done(f"The change of {work.ref} is older than what is already known.", REASON_OLDER_EVENT)
    if link.link_state == LINK_DELETED_ON_FORGE or await work.session.scalar(
        select(deletions.is_told(work.integration.id, event.external_id))
    ):
        await work.session.flush()
        return done(f"{work.ref} was deleted on the forge; later changes are not taken over.", REASON_UNCHANGED)
    if (link.applied or {}).get(mirror_applied.GONE):
        await work.session.flush()
        return done(f"{work.ref} was transferred away; later changes are not taken over.", REASON_UNCHANGED)
    return None


async def take_newest(work: MirrorWork, link: MirroredIssue) -> ProcessResult:
    """Take over the text and state of the event's issue, unless it comes too late (:func:`_too_late`)."""
    if (late := await _too_late(work, link)) is not None:
        return late
    event, known = work.event, link.provider_updated_at
    same_second = known is not None and event.updated_at == known
    issue = await lock_issue(work.session, link)
    if issue is None:  # pragma: no cover - the locked link names it
        return without_issue(work, link)
    if not work.owns(issue):
        return moved_away(work)
    link.provider_updated_at = event.updated_at
    state = event.state if not same_second or event.action != intake.ACTION_EDITED else None
    note = _follow_state(link, state, event.state_reason)
    incoming = _same_second_texts(work, link) if same_second else work.texts(link)
    if event.action == intake.ACTION_TRANSFERRED and not (event.body or "").strip():
        # The issue is on its way out: an empty text there does not say someone emptied it.
        incoming.pop(mirror_applied.DESCRIPTION, None)
        if not (event.title or "").strip():
            incoming.pop(mirror_applied.SUBJECT, None)
    return await _take_over(work, link, issue, incoming, note)


def _same_second_texts(work: MirrorWork, link: MirroredIssue) -> dict[str, str | None]:
    """The fields an edit of the same second changed, when the text before is the latest known."""
    if work.event.action != intake.ACTION_EDITED:
        return {}
    latest = (link.applied or {}).get(mirror_applied.LATEST) or {}
    before = mirror_applied.fingerprints(work.texts_before(link))
    now = work.texts(link)
    return {name: now[name] for name, text_before in before.items() if text_before == latest.get(name)}


def _follow_state(link: MirroredIssue, state: str | None, reason: str | None) -> str | None:
    """Remember the forge state; the comment about it when it changed."""
    if state not in _STATES or state == link.external_state:
        return None
    was = link.external_state
    link.external_state = state
    if state == notes.STATE_OPEN and was != notes.STATE_CLOSED:
        return None
    return notes.state_note(link, state, reason)


async def _take_over(
    work: MirrorWork, link: MirroredIssue, issue: Issue, incoming: dict[str, str | None], note: str | None
) -> ProcessResult:
    """Write the fields of *incoming* the team did not change, and *note*, in one history entry."""
    wanted, kept = await _compare(work, link, issue, incoming)
    if wanted and await held_back(work, issue):
        kept, wanted = [*kept, *wanted], {}
    if wanted:
        written = await _write(work, issue, wanted, note)
        kept = [*kept, *(name for name in wanted if name not in written)]
        wanted = written
        _remember(link, mirror_applied.TAKEN, mirror_applied.fingerprints(written))
    if wanted:
        note = None
    if note is not None:
        await comment(work, issue, note)
    await work.session.flush()
    return _outcome(work, issue, wanted, kept, noted=work.event.action != intake.ACTION_EDITED)


async def _compare(
    work: MirrorWork, link: MirroredIssue, issue: Issue, incoming: dict[str, str | None]
) -> tuple[dict[str, str | None], list[str]]:
    """The fields to write, and the ones changed in Specivo; the link learns the newest forge values."""
    if not incoming:
        return {}, []
    current = {name: mirror_applied.fingerprint(getattr(issue, name)) for name in incoming}
    latest = mirror_applied.fingerprints(incoming)
    taken = (link.applied or {}).get(mirror_applied.TAKEN)
    if taken is None:
        taken = await _never_edited(work, issue, current)
    # A value the team typed that is also the forge's, now or before this event, counts as taken from there.
    before = (link.applied or {}).get(mirror_applied.LATEST) or {}
    same = {name: value for name, value in current.items() if value in (latest[name], before.get(name))}
    taken = {**taken, **same}
    _remember(link, mirror_applied.LATEST, latest)
    _remember(link, mirror_applied.TAKEN, taken)
    changed = [name for name in incoming if latest[name] != current[name]]
    wanted = {name: incoming[name] for name in changed if taken.get(name) == current[name]}
    return wanted, [name for name in changed if name not in wanted]


def _remember(link: MirroredIssue, key: str, prints: dict[str, str]) -> None:
    """Merge *prints* into ``applied[key]``; the column is only written when something changed."""
    applied = dict(link.applied or {})
    merged = {**(applied.get(key) or {}), **prints}
    if applied.get(key) != merged:
        link.applied = {**applied, key: merged}


async def _never_edited(work: MirrorWork, issue: Issue, current: dict[str, str]) -> dict[str, str]:
    """The baseline of an issue mirrored before fingerprints were kept: the fields its history never changed."""
    rows = await work.session.scalars(
        select(JournalDetail.prop_key)
        .join(Journal, Journal.id == JournalDetail.journal_id)
        .join(User, User.id == Journal.user_id)
        .where(
            Journal.issue_id == issue.id,
            # $git's own entry is the description the issue was created with.
            User.login != GIT_LOGIN,
            JournalDetail.property == "attr",
            JournalDetail.prop_key.in_(current),
        )
        .distinct()
    )
    edited = set(rows)
    return {name: value for name, value in current.items() if name not in edited}


async def held_back(work: MirrorWork, issue: Issue) -> bool:
    """Whether the text comes from a private repository and the issue is open to everybody."""
    if issue.is_private or not work.repository_private:
        return False
    project = await work.session.get(Project, issue.project_id)
    return project is None or interim.forced_private(repository_private=True, project_public=bool(project.is_public))


async def _write(
    work: MirrorWork, issue: Issue, wanted: dict[str, str | None], note: str | None
) -> dict[str, str | None]:
    """Update the issue as ``$git``; the fields written, without the ones the rules of the issue's status refuse."""
    from specivo.schemas.issue import IssueUpdate
    from specivo.services.issue_service import IssueService

    git, _project = await git_and_project(work.session, work.integration)
    # None means "unchanged" there: an emptied body is an empty text.
    values: dict[str, Any] = {name: value or "" for name, value in wanted.items()}
    data = IssueUpdate(lock_version=issue.lock_version, **values)
    try:
        async with quiet.bounded(work.session, issue):
            _issue, journal = await IssueService().update_with_journal(work.session, issue, data, git, notes=note)
    except ValidationError as exc:
        # Checked before anything is written: a field that is read-only in this status, for one.
        logger.info("Issue %d keeps its %s: %s", issue.id, " and ".join(wanted), exc.code)
        if len(wanted) == 1:
            return {}
        written: dict[str, str | None] = {}
        for name, value in wanted.items():
            written |= await _write(work, issue, {name: value}, None if written else note)
        return written
    if journal is not None:
        journal.source = JOURNAL_SOURCE_FORGE
    return wanted


async def comment(work: MirrorWork, issue: Issue, note: str) -> Journal:
    """Add *note* to *issue* as ``$git``."""
    from specivo.services.journal_service import JournalService

    git, _project = await git_and_project(work.session, work.integration)
    async with quiet.bounded(work.session, issue):
        return await JournalService().add_comment(work.session, issue, git, note, source=JOURNAL_SOURCE_FORGE)


def _outcome(
    work: MirrorWork, issue: Issue, wanted: dict[str, str | None], kept: list[str], *, noted: bool
) -> ProcessResult:
    parts = []
    if wanted:
        parts.append(f"Updated the {' and '.join(wanted)} from {work.ref}.")
    if kept:
        parts.append(f"The {' and '.join(kept)} of {work.ref} changed, but the issue keeps its own.")
    if not parts:
        parts.append(f"{work.ref} was {work.event.action}." if noted else f"Nothing to change for {work.ref}.")
    reason = REASON_UPDATED if wanted else REASON_KEPT if kept else REASON_UNCHANGED
    result = done(" ".join(parts), reason)
    if wanted.get(mirror_applied.DESCRIPTION):
        result.mirrored_images = (work.integration.id, issue.description or "")
    return result
