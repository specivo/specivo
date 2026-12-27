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
   mirroring was turned on (``issue_mirror_since``). The deletion of an
   unknown issue creates nothing; its forge id is marked, so no late event of
   the same integration creates the issue either. An ``opened`` event
   creates the issue whatever its age, and never changes an existing one;
   Whatever the event, an issue the filters leave out is not created
   (:func:`.mapping.filtered`); a later event of it, a label added for one,
   asks them again;
3. ``$git`` holds ``add_issues`` in the project; else a permanent error;
4. **the claim**: ``INSERT INTO mirrored_issues ... ON CONFLICT ...
   RETURNING id`` (:func:`.work.claim`) on ``(project_id, provider, host, external_id)``. At READ
   COMMITTED a second delivery of the same issue waits on the unique index
   until the first commits, then finds the row and stops ("already
   mirrored"); if the first rolled back, the second goes on. A link whose
   issue was deleted stays (``issue_deleted``), so a redelivery never brings
   the issue back, and a reconnected repository finds its old links;
5. the hourly budget of the integration (Valkey, ``rl:issue_mirror:<id>``,
   ``ISSUE_MIRROR_ISSUES_PER_HOUR``); when it is spent the claim is rolled
   back with the rest and the row waits for its turn in the coming windows
   (``repository_delivery_retry.DeliveryDeferred``, spread by
   :func:`.budget.wait_or_drop`), or is dropped past the backlog limit. The budget is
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
project row (the issue sequence), the same for every delivery. Only a transfer
locks two link rows, in the order its event names them; should two workers wait
on each other there, the database ends one, and that delivery is tried again.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, ValidationError
from specivo.core.utils import utcnow
from specivo.hooks.providers import ForgeIssueEvent, get_provider
from specivo.models.issue import Issue
from specivo.models.issue_mirror import LINK_DELETED_ON_FORGE, MirroredIssue
from specivo.models.project import Project
from specivo.models.repository import (
    DELIVERY_IGNORED,
    DELIVERY_PROCESSED,
    RepositoryIntegration,
)
from specivo.models.user import User
from specivo.schemas.repository import IssueMirrorSettings
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import budget, deletions, mapping, notes, targets, transfers, updates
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
    claim,
    find_link,
    git_and_project,
    lock_issue,
    mark,
    waiting_delivery,
)
from specivo.services.repository_delivery_intake import other_repository
from specivo.services.repository_delivery_result import ProcessResult

logger = logging.getLogger(__name__)

BUDGET_PREFIX = budget.ISSUES.prefix
#: A change that arrived before the ``opened`` event of its issue is tried this long after that one is due.
_AFTER_OPENED_SECONDS = 60

#: The fields a new issue is created with; the status it would have by now is set after that, by the workflow's rules.
_CREATED_WITH = frozenset({mapping.TRACKER, mapping.PRIORITY, mapping.ASSIGNEE, mapping.VERSION, mapping.TAG})

REASON_ALREADY_MIRRORED = "already_mirrored"
REASON_ISSUE_DELETED = updates.REASON_ISSUE_DELETED
REASON_NOT_MIRRORED = "not_mirrored"
REASON_WAITS_FOR_OPENED = "waits_for_opened"
REASON_MIRRORED = "mirrored"
REASON_TRACKER_REQUIRES_METADATA = retry.REASON_TRACKER_REQUIRES_METADATA


async def process_issue_delivery(
    session: AsyncSession, integration: RepositoryIntegration, payload: dict[str, Any], *, received_at: datetime
) -> ProcessResult:
    """Mirror one ``issues`` delivery (module docstring); returns the ``ProcessResult`` for the delivery log."""
    refused = refusal(integration, payload)
    block = mirror_settings(integration)
    if refused is not None or block is None:
        return refused or _turned_off()
    event = get_provider(integration.provider).parse_issue(payload)
    if event is None or event.action not in MIRRORED_ACTIONS:
        return ProcessResult(
            DELIVERY_IGNORED,
            "The payload does not describe an issue change that is mirrored.",
            reason=REASON_NOT_AN_ISSUE,
            clear_payload=True,
        )
    work = await start_work(session, integration, event, received_at)
    known = await _handle_known(work, block)
    return known if known is not None else await _create(work, block)


def _turned_off() -> ProcessResult:
    return ProcessResult(
        DELIVERY_IGNORED,
        "Issue mirroring was turned off before this delivery was processed.",
        reason=REASON_MIRRORING_OFF,
        clear_payload=True,
    )


def refusal(integration: RepositoryIntegration, payload: dict[str, Any]) -> ProcessResult | None:
    """Why the integration, as it is now, does not mirror *payload*; None when it does."""
    return wrong_repository(integration, payload) or switched_off(integration)


def switched_off(integration: RepositoryIntegration) -> ProcessResult | None:
    """The answer of an integration that mirrors nothing any more; None while it does."""
    if not integration.is_active:
        return ProcessResult(DELIVERY_IGNORED, retry.DETAIL_DISABLED, reason=retry.REASON_DISABLED, clear_payload=True)
    return None if mirroring_enabled(integration) else _turned_off()


def wrong_repository(integration: RepositoryIntegration, payload: dict[str, Any]) -> ProcessResult | None:
    """The answer to a payload that names another repository than the integration; None when it does not."""
    mismatch = other_repository(get_provider(integration.provider), integration, payload)
    if mismatch is not None:
        # The address changed while the delivery waited: someone else's issue text is never kept.
        return ProcessResult(DELIVERY_IGNORED, mismatch, reason=REASON_OTHER_REPOSITORY, clear_payload=True)
    return None


async def start_work(
    session: AsyncSession, integration: RepositoryIntegration, event: ForgeIssueEvent, received_at: datetime
) -> MirrorWork:
    """The delivery at hand, with the lock timeout of the transaction set (module docstring, step 2)."""
    host = mirror_text.mirror_host(integration.provider, integration.repo_url)
    if host is None:
        raise ValueError("The repository address has no host")
    await session.execute(text("SELECT set_config('lock_timeout', '10s', true)"))
    return MirrorWork(session, integration, event, host, received_at)


def since_turned_on(integration: RepositoryIntegration, created_at: datetime | None) -> bool:
    """Whether something created at *created_at* on the forge is newer than mirroring being turned on."""
    since = integration.issue_mirror_since
    # The forge's times have whole seconds.
    return since is not None and created_at is not None and created_at >= since.replace(microsecond=0)


async def _handle_known(work: MirrorWork, block: IssueMirrorSettings) -> ProcessResult | None:
    """The outcome of an event that needs no new issue; None when one has to be created."""
    event = work.event
    if event.action == ACTION_OPENED:
        return await transfers.wait_for_old_repository(work)
    found = await find_link(work, event.external_id)
    if found is not None:
        return await updates.apply_change(work, found)
    if event.action == ACTION_DELETED:
        return await _deleted_unknown(work)
    await wait_for_opened(work)
    in_time = since_turned_on(work.integration, event.created_at)
    creates = in_time and _left_out(work, block) is None
    if event.action == ACTION_TRANSFERRED and await transfers.settle_unknown(work, creates=creates):
        return updates.done(f"{work.ref} was transferred; the new issue has its own.", updates.REASON_UNCHANGED)
    if in_time:
        return None
    return ProcessResult(
        DELIVERY_IGNORED,
        f"{work.ref} is not mirrored: it was opened before mirroring was turned on.",
        reason=REASON_NOT_MIRRORED,
        clear_payload=True,
    )


#: Why the filters leave an issue out, for the delivery log.
_FILTERED = {
    mapping.FILTERED_BOT: "it was opened by a bot",
    mapping.FILTERED_LABEL_MISSING: "it has none of the wanted labels",
    mapping.FILTERED_LABEL_EXCLUDED: "it has an excluded label",
    mapping.FILTERED_LABELS_UNKNOWN: "the delivery does not say which labels it has",
}


def _left_out(work: MirrorWork, block: IssueMirrorSettings) -> ProcessResult | None:
    """The answer when the filters leave the event's issue out; None when it may be created."""
    event = work.event
    why = mapping.filtered(block.filters, mapping.picture_of(event).labels, is_bot=event.reporter_is_bot)
    if why is None:
        return None
    return ProcessResult(
        DELIVERY_IGNORED,
        f"{work.ref} is not mirrored: {_FILTERED[why]}.",
        reason=retry.REASON_FILTERED,
        clear_payload=True,
    )


async def _deleted_unknown(work: MirrorWork) -> ProcessResult:
    """The deletion of an issue that has no link yet: nothing is created, now or later."""
    await mark(work, LINK_DELETED_ON_FORGE)
    found = await find_link(work, work.event.external_id)
    if found is None:
        raise busy("The issue is being mirrored by another delivery")
    if found.foreign or found.link.issue_id is not None:
        # Another delivery mirrored it in the meantime.
        return await updates.apply_change(work, found)
    return ProcessResult(
        DELIVERY_IGNORED,
        f"{work.ref} was deleted on the forge before it was mirrored; no issue is created for it.",
        reason=REASON_NOT_MIRRORED,
        clear_payload=True,
    )


async def wait_for_opened(work: MirrorWork) -> None:
    """Give a change back while the ``opened`` event of its unknown issue waits: that one creates the issue."""
    due = await waiting_delivery(work.session, work.integration.id, ACTION_OPENED, work.event.external_id)
    if due is not None:
        raise retry.DeliveryDeferred(
            max(due, utcnow()) + timedelta(seconds=_AFTER_OPENED_SECONDS),
            f"{work.ref} waits for the delivery that creates it.",
            reason=REASON_WAITS_FOR_OPENED,
        )


async def _create(work: MirrorWork, block: IssueMirrorSettings) -> ProcessResult:
    """Claim the forge issue and create its Specivo issue; then what the event says beyond "it exists"."""
    if (left_out := _left_out(work, block)) is not None:
        found = await find_link(work, work.event.external_id) if work.event.action == ACTION_OPENED else None
        return left_out if found is None else await _already_mirrored(work, found)
    session, integration, event = work.session, work.integration, work.event
    git, project = await git_and_project(session, integration)
    facts = mirror_text.facts(event, work.host, integration.current_repo_name)
    link_id = await _claim(work, facts)
    if link_id is None:
        # Asked before the link is read, as in ``work.find_mark``.
        told = await session.scalar(select(deletions.is_told(integration.id, event.external_id)))
        found = await find_link(work, event.external_id)
        if found is None:
            if told:
                return updates.deleted_before(work)
            raise busy("The issue is being mirrored by another delivery")
        if event.action == ACTION_OPENED:
            return await _already_mirrored(work, found)
        return await updates.apply_change(work, found)
    entry = await _spend_budget(integration.id)
    try:
        result = await _mirror(work, project, block, git, facts, link_id)
        await _after_create(work, block, project, git, result)
        return result
    except BaseException:
        # The work rolls back: the budget it spent is taken back with it.
        await _release_budget(integration.id, entry)
        raise


async def _after_create(
    work: MirrorWork, block: IssueMirrorSettings, project: Project, git: User, result: ProcessResult
) -> None:
    """An issue first seen closed or transferred gets the status or comment, and link state it would have by now."""
    event = work.event
    closed = event.state == notes.STATE_CLOSED
    transferred = event.action == ACTION_TRANSFERRED
    if not closed and not transferred:
        return
    found = await find_link(work, event.external_id)
    issue = await lock_issue(work.session, found.link) if found is not None else None
    if found is None or issue is None:  # pragma: no cover - created a moment ago in this transaction
        return
    if closed:
        status = await targets.resolve(
            work.session, project, block, mapping.picture_of(event), git, wanted={mapping.STATUS}
        )
        note = notes.state_note(found.link, notes.STATE_CLOSED, event.state_reason)
        done = await updates.take_over(work, found.link, issue, {}, status, note)
        if done.reason != updates.REASON_UNCHANGED or status.problems:
            result.detail += f" {done.detail}"
    if transferred:
        result.detail += f" {(await updates.apply_change(work, found)).detail}"


async def _mirror(
    work: MirrorWork,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
    facts: mirror_text.MirrorFacts,
    link_id: int,
) -> ProcessResult:
    """Create the issue for the claimed link *link_id*, and record its values, source, tags and watchers."""
    session, integration, event = work.session, work.integration, work.event
    picture = mapping.picture_of(event)
    values = await targets.resolve(session, project, block, picture, git, wanted=_CREATED_WITH)
    issue = await _create_issue(work, project, block, git, facts, values)
    applied = {
        **mirror_applied.initial(issue, values.by_rule.keys()),
        mirror_applied.SEEN: picture.stored(),
    }
    if event.reporter_is_bot:
        applied[mirror_applied.BOT] = True
    if issue.is_private:
        applied[mirror_applied.PRIVATE] = True
    if values.tags:
        from specivo.services.tag_service import TagService

        await TagService().change_issue_tags(session, project, issue.id, values.tags, frozenset(), git)
        applied[mirror_applied.TAGS] = sorted(values.tags)
    await session.execute(
        update(MirroredIssue)
        .where(MirroredIssue.id == link_id)
        .values(issue_id=issue.id, applied=applied)
        .execution_options(synchronize_session=False)
    )
    ref = f"{integration.current_repo_name}#{event.number}"
    await add_source_ref(session, issue.id, integration.provider, ref)
    if block.notify_user_ids:
        from specivo.services.watcher_service import WatcherService

        await WatcherService().watch_many(session, issue, block.notify_user_ids)
    return ProcessResult(
        DELIVERY_PROCESSED,
        _detail(issue.display_key, ref, values.problems, url_differed=facts.url_differed),
        reason=REASON_MIRRORED,
        clear_payload=True,
        mirrored_images=(integration.id, issue.description) if issue.description else None,
    )


def _detail(key: str, ref: str, problems: Iterable[targets.Problem], *, url_differed: bool) -> str:
    parts = [f"Created {key} from {ref}.", *map(str, problems)]
    if url_differed:
        parts.append("The payload's issue link did not match the repository; Specivo built its own.")
    return " ".join(parts)


async def _claim(work: MirrorWork, facts: mirror_text.MirrorFacts) -> int | None:
    """Claim the link row (:func:`~.work.claim`); its id, or None when the issue was mirrored here before."""
    integration, event = work.integration, work.event
    return await claim(
        work,
        dict(
            project_id=integration.project_id,
            integration_id=integration.id,
            provider=integration.provider,
            host=facts.host,
            external_repo_id=integration.external_repo_id,
            external_id=event.external_id,
            external_number=event.number,
            repo_full_name=integration.current_repo_name,
            external_url=facts.url,
            reporter_login=facts.reporter_login,
            reporter_association=facts.reporter_association,
            external_state=(event.state or "")[:20] or None,
            provider_updated_at=event.updated_at,
            # Filled in with the issue; a marker taken over is a link from here on.
            applied={},
        ),
    )


async def _already_mirrored(work: MirrorWork, found: FoundLink) -> ProcessResult:
    """The answer to an ``opened`` event of an issue mirrored before: it never changes the issue."""
    if found.foreign:
        logger.warning(
            "Integration %d opened issue %s, which another repository of its project has",
            work.integration.id,
            work.event.external_id,
        )
        return updates.not_ours(work)
    if found.link.issue_id is None:
        return updates.without_issue(work, found.link)
    await updates.adopt(work, found.link)
    await work.session.flush()
    key = await work.session.scalar(
        select(func.concat(Issue.project_key, "-", Issue.sequence_number)).where(Issue.id == found.link.issue_id)
    )
    return updates.done(f"{work.ref} is already mirrored as {key}.", REASON_ALREADY_MIRRORED)


async def _spend_budget(integration_id: int) -> str | None:
    """Spend one of the integration's issues this hour (:func:`.budget.spend`)."""
    return await budget.spend(budget.ISSUES, integration_id)


async def _release_budget(integration_id: int, entry: str | None) -> None:
    await budget.release(budget.ISSUES, integration_id, entry)


async def _create_issue(
    work: MirrorWork,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
    facts: mirror_text.MirrorFacts,
    values: targets.Values,
) -> Issue:
    """Create the issue as ``$git`` with *values*. Its privacy is the setting's: no rule has a say in it."""
    from specivo.schemas.issue import IssueCreate
    from specivo.services.issue_service import CreateChecks, IssueService

    session, integration, event = work.session, work.integration, work.event
    tracker_id, assignee_id = values.fields[mapping.TRACKER], values.fields[mapping.ASSIGNEE]
    if tracker_id is None:  # pragma: no cover - the settings model requires it while enabled
        raise ValueError("No tracker is set for mirrored issues")
    data = IssueCreate(
        project_key=project.key,
        tracker_id=tracker_id,
        priority_id=values.fields.get(mapping.PRIORITY),
        fixed_version_id=values.fields.get(mapping.VERSION),
        subject=mirror_text.subject(event, integration.provider),
        description=mirror_text.description(event, facts.url, integration.provider),
        assigned_to_id=assignee_id,
        is_private=effective_private(block, integration, project, repository_private=event.repo_private),
    )
    try:
        return await IssueService().create(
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


def _named_recipients(block: IssueMirrorSettings, assignee_id: int | None) -> list[int]:
    """Who hears about the new issue by name, past the agent-activity filter: the notify list, and the assignee.

    The assignee's row keeps its stronger reason (``assigned``); being named
    only lifts the filter.
    """
    named = list(block.notify_user_ids)
    if assignee_id is not None:
        named.append(assignee_id)
    return list(dict.fromkeys(named))
