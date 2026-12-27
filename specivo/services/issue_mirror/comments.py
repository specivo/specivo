"""Comments on mirrored issues: ``issue_comment`` events, copied as comments by ``$git``.

**Whose word counts.** The trust model of :mod:`.work` holds here too: a
delivery proves which integration it came through, everything in it is a
claim. A comment has no rights of its own. Every event names an issue, that
issue's link is looked up first, and a comment is only ever looked up inside
the link, never by its own id alone. So nothing is written unless

- the integration may change the link (:func:`~.work.may_change`), under the
  issue's present forge id: after a transfer the old repository has no say,
  but to delete a copy it supplied itself (:func:`_resolve`);
- the Specivo issue exists and is still in the integration's project
  (:meth:`~.work.MirrorWork.owns`).

New text also needs an issue that is still followed on the forge, and never
comes from a private repository into an issue open to everybody. A deletion
only takes text away, so it needs neither of the two.

What an event does then:

- **A new comment** is added, once. The first line says who wrote it and links
  there (:func:`.text.comment`). An edit of a comment that is not known adds it
  too, if it was written while mirroring was on. A comment from before the
  issue was transferred here is never added: it is on the issue already.
- **After a transfer** a comment may have another id. An unknown one from before
  it is recognized by its author and the second it was written in, and is the
  new repository's from then on (:func:`_handed_over`).
- **An edit** replaces the text, unless someone changed it in Specivo (until it
  is the forge's text again). An older event does nothing; of an event of the
  same second only an edit of the latest text known counts.
- **A deletion** replaces the text with a short note, whatever it is by then,
  and the comment is let go: no later event finds it. One accepted before the
  integration was disabled or mirroring turned off still does that, and nothing
  else (:func:`_only_remove`). A deletion that comes
  before its comment leaves a row behind, so the comment is not added after it.
  Such a row counts only for the repository that said it.
- **An event that comes before its issue** waits: while a delivery that creates
  the issue waits, and else a few minutes. It never creates the issue.

Comments by bots are copied like any other. Specivo sends nothing to the
forge, so no comment comes back as its own echo.

The lock order is the link, then the issue, then the issue's history.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.hooks.providers import ForgeIssueCommentEvent, get_provider
from specivo.models.issue import Issue
from specivo.models.issue_mirror import LINK_LINKED, MirroredComment, MirroredIssue
from specivo.models.journal import Journal
from specivo.models.repository import DELIVERY_IGNORED, RepositoryIntegration
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import budget, deletions, notes, processing, updates
from specivo.services.issue_mirror import text as mirror_text
from specivo.services.issue_mirror.intake import (
    ACTION_CREATED,
    ACTION_DELETED,
    MIRRORED_COMMENT_ACTIONS,
    REASON_NOT_AN_ISSUE_COMMENT,
)
from specivo.services.issue_mirror.settings import comments_enabled
from specivo.services.issue_mirror.work import FoundLink, MirrorWork, find_link, git_and_project, lock_issue
from specivo.services.journal_service import JournalService
from specivo.services.repository_delivery_result import ProcessResult

REASON_COPIED = "comment_copied"
REASON_PRIVATE_TEXT = "private_text"
#: How long a comment waits for an issue no delivery has told about yet, and the least time between two looks.
_ISSUE_WITHIN = timedelta(minutes=10)
_ISSUE_RETRY = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class _Target:
    """What :func:`_resolve` found: the event's row, and whether its sender is the issue's *present* repository."""

    row: MirroredComment | None
    present: bool


@dataclass(frozen=True, slots=True)
class _Comment:
    """The comment at hand, its row (*known*) if it has one, on its locked link and issue."""

    work: MirrorWork
    event: ForgeIssueCommentEvent
    link: MirroredIssue
    issue: Issue
    known: MirroredComment | None

    def text(self, body: str) -> str:
        link = self.link
        url = mirror_text.comment_url(link.host, link.repo_full_name, link.external_number, self.event.external_id)
        return mirror_text.comment(self.event, body, url, link.provider)


async def process_comment_delivery(
    session: AsyncSession, integration: RepositoryIntegration, payload: dict[str, Any], *, received_at: datetime
) -> ProcessResult:
    """Mirror one ``issue_comment`` delivery (module docstring)."""
    event = _read(integration, payload)
    if isinstance(event, ProcessResult):
        return event
    work = await processing.start_work(session, integration, event.issue, received_at)
    if (off := processing.switched_off(integration)) is not None:
        return await _only_remove(work, event) or off
    found = await find_link(work, event.issue.external_id)
    if found is None:
        return await _without_link(work)
    link = found.link
    target = await _resolve(work, event, found)
    if isinstance(target, ProcessResult):
        return target
    if link.issue_id is not None and target.present:
        await updates.adopt(work, link)
    issue = await lock_issue(session, link)
    if issue is None:
        return updates.without_issue(work, link)
    if not work.owns(issue):
        return updates.moved_away(work)
    result = await _apply(_Comment(work, event, link, issue, target.row))
    await session.flush()
    return result


def _read(integration: RepositoryIntegration, payload: dict[str, Any]) -> ForgeIssueCommentEvent | ProcessResult:
    """The event of the payload, or the answer when nothing is done about it, as the integration is now."""
    if (refused := processing.wrong_repository(integration, payload)) is not None:
        return refused
    event = get_provider(integration.provider).parse_issue_comment(payload)
    if event is None or event.action not in MIRRORED_COMMENT_ACTIONS:
        return _ignored("The payload does not describe a comment that is mirrored.", REASON_NOT_AN_ISSUE_COMMENT)
    if event.action != ACTION_DELETED and (off := processing.switched_off(integration)) is not None:
        return off
    if event.action == ACTION_CREATED and not comments_enabled(integration):
        return _not_copied()
    return event


async def _only_remove(work: MirrorWork, event: ForgeIssueCommentEvent) -> ProcessResult | None:
    """A deletion that was accepted before mirroring was turned off: the copy loses its text; None without one.

    Nothing else is written: no mark, and the link is not followed again.
    """
    found = await find_link(work, event.issue.external_id)
    target = await _resolve(work, event, found) if found is not None else None
    if found is None or not isinstance(target, _Target) or target.row is None or target.row.journal_id is None:
        return None
    issue = await lock_issue(work.session, found.link)
    if issue is None or not work.owns(issue):
        return None
    return await _delete(_Comment(work, event, found.link, issue, target.row), target.row)


async def _resolve(work: MirrorWork, event: ForgeIssueCommentEvent, found: FoundLink) -> _Target | ProcessResult:
    """The one row the event is about, if there is one, or the answer to a sender that may do nothing.

    The only place that looks a comment up. A row belongs to the forge issue
    it was supplied under: an integration is let through to the rows of an
    issue id by :func:`~.work.may_change` on the link row of that id, also
    once the issue moved on, and after its repository was connected again.

    - The repository the issue is in now may do everything, with its own rows
      and with a copy an earlier repository supplied (:func:`_handed_over`).
    - An earlier one may delete a copy it supplied, and nothing else.
    """
    own = select(MirroredComment).where(
        MirroredComment.mirrored_issue_id == found.link.id,
        MirroredComment.supplied_under == event.issue.external_id,
        MirroredComment.external_id == event.external_id,
    )
    row: MirroredComment | None = await work.session.scalar(own.execution_options(populate_existing=True))
    if (no_say := updates.no_say(work, found)) is None:
        return _Target(row or await _handed_over(work, event, found.link), present=True)
    takes_back = not found.foreign and event.action == ACTION_DELETED and row is not None and row.journal_id is not None
    return _Target(row, present=False) if takes_back else no_say


async def _handed_over(work: MirrorWork, event: ForgeIssueCommentEvent, link: MirroredIssue) -> MirroredComment | None:
    """The copy an earlier repository supplied of the comment, which may have another id since the transfer.

    Written in the same second, it is the one with the same id, or, of a
    comment from before the transfer, the only one by the same author. When
    two could be meant neither is taken. Rows without text are never meant:
    what was deleted before a transfer is not in the new repository.
    """
    if event.created_at is None:
        return None
    copies = (
        await work.session.scalars(
            select(MirroredComment)
            .where(
                MirroredComment.mirrored_issue_id == link.id,
                MirroredComment.supplied_under != event.issue.external_id,
                MirroredComment.journal_id.is_not(None),
                MirroredComment.provider_created_at == event.created_at,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    meant = [copy for copy in copies if copy.external_id == event.external_id]
    if not meant and event.author_id and _from_before_transfer(event, link):
        meant = [copy for copy in copies if copy.author_id == event.author_id]
    return meant[0] if len(meant) == 1 else None


def _ignored(detail: str, reason: str) -> ProcessResult:
    return ProcessResult(DELIVERY_IGNORED, detail, reason=reason, clear_payload=True)


def _not_copied() -> ProcessResult:
    return _ignored("Comments of this repository are not copied.", retry.REASON_COMMENTS_OFF)


async def _without_link(work: MirrorWork) -> ProcessResult:
    """Wait for the issue of the comment, or give it up."""
    await processing.wait_for_opened(work)
    expected = processing.since_turned_on(work.integration, work.event.created_at)
    waited = utcnow() - work.received_at
    if expected and waited < _ISSUE_WITHIN:
        # Each wait is as long as all before it, so made-up issue ids cost the sweeper few looks.
        raise retry.DeliveryDeferred(
            utcnow() + max(_ISSUE_RETRY, min(waited, _ISSUE_WITHIN - waited)),
            f"A comment on {work.ref} waits for its issue.",
            reason=budget.REASON_WAITS_FOR_ISSUE,
        )
    return _ignored(f"A comment on {work.ref}, which is not mirrored.", retry.REASON_COMMENT_WITHOUT_ISSUE)


async def _apply(comment: _Comment) -> ProcessResult:
    """What the event does to its comment, on a link and issue the integration may change."""
    event, ref = comment.event, comment.work.ref
    known = comment.known
    if known is not None and known.journal_id is None:
        return updates.done(f"This comment on {ref} was deleted before.", updates.REASON_UNCHANGED)
    if known is not None:
        # A copy that was handed over goes by the ids of the present repository now.
        known.supplied_under, known.external_id = event.issue.external_id, event.external_id
    if event.action == ACTION_DELETED:
        return await _delete(comment, known)
    if comment.link.link_state != LINK_LINKED:
        return updates.done(f"{ref} is not followed any more.", updates.REASON_UNCHANGED)
    if known is None:
        return await _add(comment)
    if event.action == ACTION_CREATED:
        return updates.done(f"This comment on {ref} is copied already.", updates.REASON_UNCHANGED)
    return await _edit(comment, known)


def _from_before_transfer(event: ForgeIssueCommentEvent, link: MirroredIssue) -> bool:
    """Whether the comment was written before the issue was transferred here (also when that is not known)."""
    moved_at = (link.applied or {}).get(mirror_applied.MOVED_AT)
    return moved_at is not None and (event.created_at is None or event.created_at <= datetime.fromisoformat(moved_at))


def _is_new_here(comment: _Comment) -> bool:
    """Whether an unknown comment is to be added: not one written before the issue came here."""
    event, integration = comment.event, comment.work.integration
    if _from_before_transfer(event, comment.link):
        return False
    return event.action == ACTION_CREATED or processing.since_turned_on(integration, event.created_at)


async def _add(comment: _Comment) -> ProcessResult:
    work, event = comment.work, comment.event
    if not _is_new_here(comment):
        return _ignored(
            f"A comment on {work.ref} from before it was mirrored here is not copied.", processing.REASON_NOT_MIRRORED
        )
    if not comments_enabled(work.integration):
        return _not_copied()
    if await updates.held_back(work, comment.issue):
        return _kept_private(work)
    if await _is_told_deleted(comment):
        return updates.done(f"This comment on {work.ref}, or the issue, was deleted before.", updates.REASON_UNCHANGED)
    text = comment.text(event.body)
    entry = await budget.spend(budget.COMMENTS, work.integration.id)
    try:
        journal = await updates.comment(work, comment.issue, text)
        work.session.add(
            MirroredComment(
                mirrored_issue_id=comment.link.id,
                supplied_under=event.issue.external_id,
                external_id=event.external_id,
                journal_id=journal.id,
                provider_created_at=event.created_at,
                author_id=event.author_id,
                provider_updated_at=event.updated_at,
                taken=mirror_applied.fingerprint(text),
            )
        )
        await work.session.flush()
    except BaseException:
        # The work rolls back: the budget it spent is taken back with it.
        await budget.release(budget.COMMENTS, work.integration.id, entry)
        raise
    return _with_images(work, f"Copied a comment on {work.ref} to {comment.issue.display_key}.", REASON_COPIED, text)


async def _is_told_deleted(comment: _Comment) -> bool:
    """Whether a deletion of the comment, or of its issue, waits or was given up."""
    work = comment.work
    integration_id, issue_id = work.integration.id, work.event.external_id
    told = or_(
        deletions.is_told(integration_id, issue_id),
        deletions.is_told(integration_id, issue_id, comment.event.external_id),
    )
    return bool(await work.session.scalar(select(told)))


def _kept_private(work: MirrorWork) -> ProcessResult:
    return updates.done(
        f"The repository is private and the issue of {work.ref} is not: the comment's text stays out of it.",
        REASON_PRIVATE_TEXT,
    )


def _with_images(work: MirrorWork, detail: str, reason: str, text: str) -> ProcessResult:
    result = updates.done(detail, reason)
    result.mirrored_images = (work.integration.id, text)
    return result


async def _copy(comment: _Comment, known: MirroredComment) -> Journal:
    """The Specivo comment of *known*, read under the lock its editors take."""
    session = comment.work.session
    await JournalService().lock_issue(session, comment.issue.id)
    return await session.get_one(Journal, known.journal_id, populate_existing=True)


async def _edit(comment: _Comment, known: MirroredComment) -> ProcessResult:
    work, event = comment.work, comment.event
    if not _is_newer(comment, known):
        return updates.done(
            f"The change of a comment on {work.ref} is older than what is already known.", updates.REASON_OLDER_EVENT
        )
    known.provider_updated_at = event.updated_at
    journal = await _copy(comment, known)
    text = comment.text(event.body)
    current, incoming = mirror_applied.fingerprint(journal.notes), mirror_applied.fingerprint(text)
    if current == incoming:
        known.taken = incoming
        return updates.done(f"Nothing to change for a comment on {work.ref}.", updates.REASON_UNCHANGED)
    if current != known.taken:
        # The forge's newest text all the same: once the comment holds it again it is followed again.
        known.taken = incoming
        return updates.done(
            f"A comment on {work.ref} changed, but the text changed in Specivo stays.", updates.REASON_KEPT
        )
    if await updates.held_back(work, comment.issue):
        return _kept_private(work)
    if await _is_told_deleted(comment):
        return updates.done(f"This comment on {work.ref}, or the issue, was deleted before.", updates.REASON_UNCHANGED)
    git, _project = await git_and_project(work.session, work.integration)
    await JournalService().edit_comment(work.session, journal, git, text)
    known.taken = incoming
    return _with_images(work, f"Updated a comment on {work.ref}.", updates.REASON_UPDATED, text)


def _is_newer(comment: _Comment, known: MirroredComment) -> bool:
    event, last = comment.event, known.provider_updated_at
    if event.updated_at is None or last is None or event.updated_at != last:
        return event.updated_at is not None and (last is None or event.updated_at > last)
    # The forge's times have whole seconds: the text before the edit tells which one is later.
    before = event.body_from
    return before is not None and mirror_applied.fingerprint(comment.text(before)) == known.taken


async def _delete(comment: _Comment, known: MirroredComment | None) -> ProcessResult:
    from specivo.services.repository_hooks import get_git_user

    work = comment.work
    if known is None:
        event = comment.event
        work.session.add(
            MirroredComment(
                mirrored_issue_id=comment.link.id,
                supplied_under=event.issue.external_id,
                external_id=event.external_id,
                provider_created_at=event.created_at,
            )
        )
        await budget.spend(budget.COMMENT_MARKS, work.integration.id)
        detail = f"A comment on {work.ref} was deleted; no copy of it was found."
        if mirror_applied.MOVED_AT in (comment.link.applied or {}):
            detail += (
                " Comments may have other ids since the transfer: if the issue has a copy, remove its text by hand."
            )
        return updates.done(detail, updates.REASON_UNCHANGED)
    journal = await _copy(comment, known)
    # Whatever $git may do in the project by now: taking the text away needs no right to add any.
    git = await get_git_user(work.session)
    await JournalService().edit_comment(work.session, journal, git, notes.comment_deleted_note(comment.link.provider))
    known.journal_id = known.taken = known.author_id = None
    return updates.done(f"Removed the text of a comment deleted on {work.ref}.", updates.REASON_UPDATED)
