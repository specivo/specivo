"""The worker side of issue mirroring: one Specivo issue per forge issue, per project.

``repository_hooks.process_delivery`` hands an accepted ``issues`` delivery
here (:func:`process_issue_delivery`), inside its transaction, with the
delivery row already locked. In order:

1. mirroring is still on and the action is one the mirror handles; else the
   row is ``ignored`` (reason ``mirroring_off``) and its payload dropped;
2. ``lock_timeout`` 10 s for the rest of the transaction, so a lock held
   elsewhere becomes a temporary error (55P03) and a retry, not a hung worker.
   Then a change to an issue mirrored before is applied to it
   (:mod:`.updates`, :mod:`.transfers`) and the rest is skipped. A change to
   an unknown issue goes on and creates it, but only when it was opened after
   mirroring was turned on (``issue_mirror_since``). An ``opened`` event
   creates the issue whatever its age, and never changes an existing one;
3. ``$git`` holds ``add_issues`` in the project; else a permanent error;
4. **the claim**: ``INSERT INTO mirrored_issues ... ON CONFLICT DO NOTHING
   RETURNING id`` on ``(project_id, provider, host, external_id)``. At READ
   COMMITTED a second delivery of the same issue waits on the unique index
   until the first commits, then finds the row and stops ("already
   mirrored"); if the first rolled back, the second goes on. A link whose
   issue was deleted stays (``issue_deleted``), so a redelivery never brings
   the issue back, and a reconnected repository finds its old links;
5. the hourly budget of the integration (Valkey, ``rl:issue_mirror:<id>``,
   ``ISSUE_MIRROR_ISSUES_PER_HOUR``); when it is spent the claim is rolled
   back with the rest and the row waits for its turn in the coming windows
   (``repository_delivery_retry.DeliveryDeferred``, spread by
   :func:`wait_or_drop`), or is dropped past the backlog limit. The budget is
   spent after the claim, while the delivery row and the link's index entry
   are locked: one Valkey call with a short timeout, an accepted exception to
   "no network while locked", so that a duplicate never spends the budget.
   When the work rolls back after that, the entry is taken back;
6. the issue, created as ``$git`` through ``IssueService.create``: the
   safe subject and description (:mod:`.text`), the tracker's default status,
   the default assignee if ``$git`` may assign them (else the issue is left
   unassigned and the delivery detail says so), the privacy of
   :func:`~.settings.effective_private`, the notify list and the assignee
   told by name (past the agent-activity filter), and ``$git`` not watching
   it. A tracker whose metadata schema requires keys is refused at save; if
   one does by now, the delivery fails (``tracker_requires_metadata``);
7. the link row gets the issue; ``issue_source_refs`` gets
   ``(github, owner/repo#8)``; the notify list watches the issue.

The lock order is the delivery row, then the link row's index entry, then the
project row (the issue sequence), the same for every delivery, so two workers
never wait on each other in a circle.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import ISSUE_MIRROR_BACKLOG_MAX
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.rate_limit import RateLimiter
from specivo.core.utils import utcnow
from specivo.hooks.providers import ForgeIssueEvent, get_provider
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.project import Project
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    DELIVERY_IGNORED,
    DELIVERY_PROCESSED,
    ISSUES_EVENT,
    RepositoryDelivery,
    RepositoryIntegration,
)
from specivo.models.user import User
from specivo.schemas.repository import IssueMirrorSettings
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import notes, transfers, updates
from specivo.services.issue_mirror import text as mirror_text
from specivo.services.issue_mirror.intake import (
    ACTION_DELETED,
    ACTION_OPENED,
    ACTION_TRANSFERRED,
    MIRRORED_ACTIONS,
    REASON_MIRRORING_OFF,
    REASON_NOT_AN_ISSUE,
    REASON_OTHER_REPOSITORY,
)
from specivo.services.issue_mirror.settings import effective_private, mirror_settings, mirroring_enabled
from specivo.services.issue_mirror.work import (
    FoundLink,
    MirrorWork,
    add_source_ref,
    busy,
    find_link,
    git_and_project,
    lock_issue,
)
from specivo.services.repository_delivery_intake import other_repository
from specivo.services.repository_delivery_result import ProcessResult

logger = logging.getLogger(__name__)

#: Valkey key prefix of the hourly budget: ``rl:issue_mirror:<integration id>``.
BUDGET_PREFIX = "issue_mirror"
_HOUR = 3600
#: A change that arrived before the ``opened`` event of its issue is tried this long after that one is due.
_AFTER_OPENED_SECONDS = 60
#: SQL: a delivery row holds an ``opened`` event (not a change to an issue).
_IS_OPENED: ColumnElement[bool] = RepositoryDelivery.payload["action"].astext == ACTION_OPENED

REASON_ALREADY_MIRRORED = "already_mirrored"
REASON_ISSUE_DELETED = updates.REASON_ISSUE_DELETED
REASON_NOT_MIRRORED = "not_mirrored"
REASON_WAITS_FOR_OPENED = "waits_for_opened"
REASON_MIRRORED = "mirrored"
REASON_TRACKER_REQUIRES_METADATA = retry.REASON_TRACKER_REQUIRES_METADATA


async def process_issue_delivery(
    session: AsyncSession, integration: RepositoryIntegration, payload: dict[str, Any]
) -> ProcessResult:
    """Mirror one ``issues`` delivery (module docstring); returns the ``ProcessResult`` for the delivery log."""

    provider = get_provider(integration.provider)
    mismatch = other_repository(provider, integration, payload)
    if mismatch is not None:
        # The address changed while the delivery waited: someone else's issue text is never kept.
        return ProcessResult(DELIVERY_IGNORED, mismatch, reason=REASON_OTHER_REPOSITORY, clear_payload=True)
    block = mirror_settings(integration)
    event = provider.parse_issue(payload)
    if block is None or not mirroring_enabled(integration):
        return ProcessResult(
            DELIVERY_IGNORED,
            "Issue mirroring was turned off before this delivery was processed.",
            reason=REASON_MIRRORING_OFF,
            clear_payload=True,
        )
    if event is None or event.action not in MIRRORED_ACTIONS:
        return ProcessResult(
            DELIVERY_IGNORED,
            "The payload does not describe an issue change that is mirrored.",
            reason=REASON_NOT_AN_ISSUE,
            clear_payload=True,
        )
    host = mirror_text.mirror_host(integration.provider, integration.repo_url)
    if host is None:
        raise ValueError("The repository address has no host")
    await session.execute(text("SELECT set_config('lock_timeout', '10s', true)"))
    work = MirrorWork(session, integration, event, host)
    known = await _handle_known(work)
    return known if known is not None else await _create(work, block)


async def _handle_known(work: MirrorWork) -> ProcessResult | None:
    """The outcome of an event that needs no new issue; None when one has to be created."""
    event = work.event
    if event.action == ACTION_OPENED:
        return await transfers.opened_by_transfer(work)
    found = await find_link(work, event.external_id, event.repo_id)
    if found is not None:
        return await updates.apply_change(work, found)
    if event.action == ACTION_TRANSFERRED and await transfers.already_there(work):
        return updates.done(f"{work.ref} was transferred and is mirrored already.", updates.REASON_UNCHANGED)
    since = work.integration.issue_mirror_since
    # The forge's times have whole seconds.
    if since is None or event.created_at is None or event.created_at < since.replace(microsecond=0):
        await _wait_for_opened(work)
        return ProcessResult(
            DELIVERY_IGNORED,
            f"{work.ref} is not mirrored: it was opened before mirroring was turned on.",
            reason=REASON_NOT_MIRRORED,
            clear_payload=True,
        )
    return None


async def _wait_for_opened(work: MirrorWork) -> None:
    """Give the delivery back while the ``opened`` event of its issue waits: it creates the issue whatever its age."""
    waiting = await work.session.scalar(
        select(RepositoryDelivery.next_attempt_at)
        .where(
            RepositoryDelivery.integration_id == work.integration.id,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.event == ISSUES_EVENT,
            _IS_OPENED,
            RepositoryDelivery.payload["issue"]["id"].astext == work.event.external_id,
        )
        .limit(1)
    )
    if waiting is not None:
        raise retry.DeliveryDeferred(
            max(waiting, utcnow()) + timedelta(seconds=_AFTER_OPENED_SECONDS),
            f"{work.ref} waits for the delivery that creates it.",
            reason=REASON_WAITS_FOR_OPENED,
        )


async def _create(work: MirrorWork, block: IssueMirrorSettings) -> ProcessResult:
    """Claim the forge issue and create its Specivo issue; then what the event says beyond "it exists"."""
    session, integration, event = work.session, work.integration, work.event
    git, project = await git_and_project(session, integration)
    facts = mirror_text.facts(event, work.host, integration.repo_full_name)
    link_id = await _claim(session, integration, event, facts)
    if link_id is None:
        found = await find_link(work, event.external_id, event.repo_id)
        if found is None:
            raise busy("The issue is being mirrored by another delivery")
        if event.action == ACTION_OPENED:
            await transfers.remember_origin(work, found.link.id)
            return await _already_mirrored(work, found)
        return await updates.apply_change(work, found)
    entry = await _spend_budget(integration.id)
    try:
        result = await _mirror(session, integration, project, block, git, event, facts, link_id)
        await transfers.remember_origin(work, link_id)
        await _after_create(work, result)
        return result
    except BaseException:
        # The work rolls back: the budget it spent is taken back with it.
        await _release_budget(integration.id, entry)
        raise


async def _after_create(work: MirrorWork, result: ProcessResult) -> None:
    """An issue first seen closed, transferred or deleted gets the comment and link state it would have by now."""
    event = work.event
    closed = event.state == notes.STATE_CLOSED
    ended = event.action in (ACTION_TRANSFERRED, ACTION_DELETED)
    if not closed and not ended:
        return
    found = await find_link(work, event.external_id, event.repo_id)
    issue = await lock_issue(work.session, found.link) if found is not None else None
    if found is None or issue is None:  # pragma: no cover - created a moment ago in this transaction
        return
    if closed:
        await updates.comment(work, issue, notes.state_note(found.link, notes.STATE_CLOSED, event.state_reason))
    if ended:
        result.detail += f" {(await updates.apply_change(work, found)).detail}"


async def _mirror(
    session: AsyncSession,
    integration: RepositoryIntegration,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
    event: ForgeIssueEvent,
    facts: mirror_text.MirrorFacts,
    link_id: int,
) -> ProcessResult:
    """Create the issue for the claimed link *link_id*, and record its source and watchers."""
    issue, unassigned = await _create_issue(session, integration, project, block, git, event, facts)
    await session.execute(
        update(MirroredIssue)
        .where(MirroredIssue.id == link_id)
        .values(issue_id=issue.id)
        .execution_options(synchronize_session=False)
    )
    ref = f"{integration.repo_full_name}#{event.number}"
    await add_source_ref(session, issue.id, integration.provider, ref)
    if block.notify_user_ids:
        from specivo.services.watcher_service import WatcherService

        await WatcherService().watch_many(session, issue, block.notify_user_ids)
    return ProcessResult(
        DELIVERY_PROCESSED,
        _detail(issue.display_key, ref, unassigned=unassigned, url_differed=facts.url_differed),
        reason=REASON_MIRRORED,
        clear_payload=True,
        mirrored_images=(integration.id, issue.description) if issue.description else None,
    )


def _detail(key: str, ref: str, *, unassigned: bool, url_differed: bool) -> str:
    parts = [f"Created {key} from {ref}."]
    if unassigned:
        parts.append("The default assignee can no longer be assigned issues here, so it was left unassigned.")
    if url_differed:
        parts.append("The payload's issue link did not match the repository; Specivo built its own.")
    return " ".join(parts)


async def _claim(
    session: AsyncSession,
    integration: RepositoryIntegration,
    event: ForgeIssueEvent,
    facts: mirror_text.MirrorFacts,
) -> int | None:
    """Insert the link row; its id, or None when the issue was mirrored into this project before."""
    stmt = (
        pg_insert(MirroredIssue)
        .values(
            project_id=integration.project_id,
            integration_id=integration.id,
            provider=integration.provider,
            host=facts.host,
            external_repo_id=event.repo_id,
            external_id=event.external_id,
            external_number=event.number,
            repo_full_name=integration.repo_full_name,
            external_url=facts.url,
            reporter_login=facts.reporter_login,
            reporter_association=facts.reporter_association,
            external_state=(event.state or "")[:20] or None,
            provider_updated_at=event.updated_at,
            applied=mirror_applied.initial(
                {
                    mirror_applied.SUBJECT: mirror_text.subject(event, integration.provider),
                    mirror_applied.DESCRIPTION: mirror_text.description(event, facts.url, integration.provider),
                }
            ),
        )
        .on_conflict_do_nothing(index_elements=["project_id", "provider", "host", "external_id"])
        .returning(MirroredIssue.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _already_mirrored(work: MirrorWork, found: FoundLink) -> ProcessResult:
    """The answer to an ``opened`` event of an issue mirrored before: it never changes the issue."""
    if found.link.issue_id is None:
        return updates.issue_deleted(work)
    from specivo.models.issue import Issue

    await updates.adopt(work, found.link)
    await work.session.flush()
    key = await work.session.scalar(
        select(func.concat(Issue.project_key, "-", Issue.sequence_number)).where(Issue.id == found.link.issue_id)
    )
    return updates.done(f"{work.ref} is already mirrored as {key}.", REASON_ALREADY_MIRRORED)


def _budget() -> RateLimiter:
    return RateLimiter(BUDGET_PREFIX, get_settings().issue_mirror_issues_per_hour, _HOUR)


async def _spend_budget(integration_id: int) -> str | None:
    """Spend one of the integration's issues this hour; else ``DeliveryDeferred`` until the window opens.

    Returns the window entry written (None when nothing was: limits off, or
    Valkey unreachable, which lets the issue through as every limit does).
    """
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return None
    allowed, _remaining, retry_after, entry = await _budget().acquire(str(integration_id))
    if not allowed:
        wait = max(int(retry_after), 1)
        logger.info("Repository %d mirrored its hourly limit of issues; the next waits %ds", integration_id, wait)
        raise retry.DeliveryDeferred(
            utcnow() + timedelta(seconds=wait),
            f"The hourly limit of {settings.issue_mirror_issues_per_hour} mirrored issues is reached; "
            f"this one waits about {wait // 60 + 1} min.",
        )
    return entry


async def _release_budget(integration_id: int, entry: str | None) -> None:
    if entry is not None:
        await _budget().release(str(integration_id), entry)


async def _create_issue(
    session: AsyncSession,
    integration: RepositoryIntegration,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
    event: ForgeIssueEvent,
    facts: mirror_text.MirrorFacts,
) -> tuple[Any, bool]:
    """Create the issue as ``$git``; also whether the default assignee had to be left out."""
    from specivo.schemas.issue import IssueCreate
    from specivo.services.issue_assignees import assignable_or_none
    from specivo.services.issue_service import CreateChecks, IssueService

    if block.tracker_id is None:  # pragma: no cover - the settings model requires it while enabled
        raise ValueError("No tracker is set for mirrored issues")
    assignee_id = block.assignee_id
    unassigned = False
    if assignee_id is not None:
        assignee_id = await assignable_or_none(session, project, assignee_id, git)
        unassigned = assignee_id is None
    data = IssueCreate(
        project_key=project.key,
        tracker_id=block.tracker_id,
        subject=mirror_text.subject(event, integration.provider),
        description=mirror_text.description(event, facts.url, integration.provider),
        assigned_to_id=assignee_id,
        is_private=effective_private(block, integration, project, repository_private=event.repo_private),
    )
    try:
        issue = await IssueService().create(
            session,
            project,
            data,
            git,
            # Privacy was authorised when the settings were saved; the assignee was checked just above;
            # the issue starts in the tracker's default status, which $git's role needs no transition for.
            checks=CreateChecks(privacy_permission=False, assignee=False, workflow=False),
            watch_author=False,
            notify_user_ids=_named_recipients(block, assignee_id),
        )
    except ValidationError as exc:
        if not (exc.field or "").startswith("metadata."):
            raise
        raise AppError(
            code=REASON_TRACKER_REQUIRES_METADATA,
            message="The tracker requires metadata that mirrored issues cannot fill.",
            status_code=422,
        ) from exc
    return issue, unassigned


def _named_recipients(block: IssueMirrorSettings, assignee_id: int | None) -> list[int]:
    """Who hears about the new issue by name, past the agent-activity filter: the notify list, and the assignee.

    The assignee's row keeps its stronger reason (``assigned``); being named
    only lifts the filter.
    """
    named = list(block.notify_user_ids)
    if assignee_id is not None:
        named.append(assignee_id)
    return list(dict.fromkeys(named))


async def _same_kind(session: AsyncSession, delivery_pk: int) -> ColumnElement[bool]:
    """SQL: rows that wait in the same line as row *delivery_pk*, the new issues or the changes to issues.

    Two lines, so an outsider who edits one waiting issue over and over
    neither delays the new issues behind it nor fills their backlog.
    """
    opened = await session.scalar(select(_IS_OPENED).where(RepositoryDelivery.id == delivery_pk))
    return _IS_OPENED if opened else _IS_OPENED.is_not(True)


async def backlog_full(session: AsyncSession, integration_id: int, event: str, line: ColumnElement[bool]) -> bool:
    """Whether ``ISSUE_MIRROR_BACKLOG_MAX`` other *event* deliveries of the integration wait in *line*."""
    waiting = await retry.waiting_count(session, integration_id, event, cap=ISSUE_MIRROR_BACKLOG_MAX + 1, line=line)
    # The row being deferred is still accepted and counted.
    return waiting - 1 >= ISSUE_MIRROR_BACKLOG_MAX


async def wait_or_drop(
    session: AsyncSession, delivery_pk: int, integration_id: int, event: str, wait: retry.DeliveryDeferred
) -> retry.Outcome:
    """A deferred row waits for its turn; past the backlog limit it is dropped without its payload.

    Rows waiting for the hourly window do not all wake when it opens: a row
    with *n* rows of the integration ahead of it waits ``n // per_hour``
    more hours, so each window wakes about as many as it can take. New issues
    and changes to issues are counted apart (:func:`_same_kind`).
    """
    line = await _same_kind(session, delivery_pk)
    if await backlog_full(session, integration_id, event, line):
        return await retry.drop(
            session,
            delivery_pk,
            "Too many issues wait for the hourly limit; this one was dropped. Redeliver it on the forge later.",
            retry.REASON_BACKLOG_FULL,
        )
    if wait.reason == retry.REASON_HOURLY_LIMIT:
        ahead = await retry.waiting_ahead(
            session, integration_id, event, delivery_pk, cap=ISSUE_MIRROR_BACKLOG_MAX, line=line
        )
        per_hour = max(get_settings().issue_mirror_issues_per_hour, 1)
        wait = retry.DeliveryDeferred(
            wait.until + timedelta(seconds=(ahead // per_hour) * _HOUR), wait.detail, reason=wait.reason
        )
    return await retry.defer(session, delivery_pk, wait)
