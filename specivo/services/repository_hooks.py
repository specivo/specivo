"""Incoming repository webhooks: record deliveries and link pushed commits to issues.

The endpoint (``specivo.hooks.router``) checks size, integration, rate limit
and signature, then calls :func:`record_delivery`, which inserts the delivery
with ``ON CONFLICT DO NOTHING``: a delivery id seen before is a duplicate and
changes nothing. A push is stored ``accepted`` and processed after commit by
the Celery task ``process_repository_delivery``, which calls
:func:`process_delivery`:

1. Parse the push with the provider adapter and refresh the default branch.
2. Collect the issue references in each commit message and in the branch
   name, limited to the project keys in the integration's scope (current
   keys and the old keys of renamed projects), and resolve them like the web
   UI does (:func:`resolve_references`).
3. Upsert the commits that reference something (``repository_commits``),
   with ``matched_user_id`` set only from a *verified* email.
4. Insert the (commit, issue) links with ``ON CONFLICT DO NOTHING``. Only the
   newly inserted ones get a journal, written by ``$git``, and the commit SHA
   appended to the issue's ``commits`` metadata (no duplicates). When the
   branch name references the issue (whether or not the message does too) and
   it is not the default branch, the branch goes to ``branches`` as well.
   A ``Fixes`` link runs its command the first time its commit is seen on
   the default branch, new link or not, claimed through
   ``issue_commit_links.fix_ran_at`` so it runs once per (commit, issue).
5. Mark the delivery ``processed``, ``ignored`` or ``failed`` with a reason.

Other events go by their kind (``ForgeProvider.event_kind``): pull/merge
requests to ``repository_pull_requests``; reviews, CI, deployments, tags and
releases to ``repository_activity``. A pushed tag is a tag, not commits.
A (commit, issue) pair someone detached is never linked again.

The delivery detail never names an issue or a project outside the scope:
references to them are not references at all (see ``specivo.hooks.refs``).
A sweeper re-queues ``accepted`` rows that are due: never processed (broker
down at commit time) or waiting for a retry, with a bounded number of tries
(``specivo.services.repository_delivery_retry``); processing is idempotent,
so a row handled twice is harmless. ``issues`` and ``issue_comment``
deliveries go to the issue mirror (``specivo.services.issue_mirror``).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote

from sqlalchemy import delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import GIT_LOGIN as GIT_LOGIN
from specivo.core.constants import (
    REPOSITORY_COMMIT_BATCH,
    REPOSITORY_COMMIT_MESSAGE_MAX_CHARS,
    REPOSITORY_DELIVERY_RETENTION_DAYS,
    REPOSITORY_MAX_REFS_PER_COMMIT,
)
from specivo.core.email_address import email_lookup_key
from specivo.core.sql_ids import id_in
from specivo.core.utils import utcnow
from specivo.hooks.providers import CommitData, PushEvent, get_provider
from specivo.hooks.refs import Keyword, Ref, extract_branch_refs, extract_ignored, extract_refs
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    DELIVERY_IGNORED,
    DELIVERY_PROCESSED,
    MIRROR_EVENTS,
    SCOPE_PROJECT_AND_SUBPROJECTS,
    IssueCommitLink,
    RepositoryCommit,
    RepositoryDelivery,
    RepositoryIntegration,
)
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.anonymous_user_service import real_users_clause

# Receiving lives in repository_delivery_intake; these names stay importable from here.
from specivo.services.repository_delivery_intake import find_integration as find_integration
from specivo.services.repository_delivery_intake import prune_payload as prune_payload
from specivo.services.repository_delivery_intake import queue_processing as queue_processing
from specivo.services.repository_delivery_intake import record_delivery as record_delivery
from specivo.services.repository_delivery_result import ProcessResult as ProcessResult
from specivo.services.repository_delivery_result import cut_detail

if TYPE_CHECKING:
    from specivo.services.repository_commands import FixState

logger = logging.getLogger(__name__)

#: The issue metadata keys commit SHAs and branch names are appended to.
COMMITS_METADATA_KEY = "commits"
BRANCHES_METADATA_KEY = "branches"


class CommitRef(NamedTuple):
    """One commit's reference to one issue.

    *source* is where the link comes from: ``"message"`` wins over
    ``"branch"``, and only message references carry a keyword and commands.
    *branch_named* says whether the branch name references the issue too,
    which is what puts the branch in the issue's ``branches`` metadata.
    """

    ref: Ref
    source: str
    branch_named: bool


_FIRST_LINE_MAX_CHARS = 200


async def get_git_user(session: AsyncSession) -> User:
    """The ``$git`` service account; RuntimeError when the migration that creates it has not run."""
    user = (await session.execute(select(User).where(User.login == GIT_LOGIN))).scalar_one_or_none()
    if user is None:
        raise RuntimeError("The $git service account is missing; run the database migrations")
    return user


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------


async def after_commit(session: AsyncSession, result: ProcessResult | None) -> None:
    """The work of a processed delivery that must wait for its commit, in a transaction of its own."""
    if result is not None and result.mirrored_images is not None:
        from specivo.services.issue_mirror.images import queue_copies

        integration_id, description = result.mirrored_images
        await queue_copies(session, description, integration_id=integration_id)


async def process_delivery(
    session: AsyncSession, delivery_row_id: int, attempt: int | None = None
) -> ProcessResult | None:
    """Process one accepted delivery. Returns None when there is nothing to do.

    Takes the row with ``FOR UPDATE SKIP LOCKED``, so two tasks for the same row
    (a retry next to the sweeper) do not both work on it, and leaves a row that
    is not due to a task queued with its current started count *attempt*
    (``repository_delivery_retry.is_due``). The try is counted (``attempts``)
    and the row leased in a commit of its own before the handler runs, then
    the row is locked again for the work, which runs in a savepoint. The
    caller commits. When processing raises, the work is rolled back to the
    savepoint and the failure is recorded (and committed) while the row is
    still locked: a temporary error waits for a retry, a permanent one ends
    the row as ``failed``. A lost connection rolls back the whole transaction,
    and the failure is recorded in a new one.
    """
    from specivo.services import repository_delivery_retry as retry
    from specivo.services.issue_mirror.deletions import only_removes, purge_waiting

    stmt = (
        select(RepositoryDelivery)
        .where(RepositoryDelivery.id == delivery_row_id, RepositoryDelivery.status == DELIVERY_ACCEPTED)
        .with_for_update(skip_locked=True)
    )
    delivery = (await session.execute(stmt)).scalar_one_or_none()
    if delivery is None or not retry.is_due(delivery, attempt):
        return None
    integration = await session.get(RepositoryIntegration, delivery.integration_id)
    if integration is None:  # pragma: no cover - the delivery is deleted with it
        return None

    delivery_pk, forge_delivery_id, integration_id = delivery.id, delivery.delivery_id, integration.id
    # Committed at the latest with the start of the try, so it holds whatever becomes of a deletion.
    if delivery.provider == integration.provider:
        await purge_waiting(session, delivery)
    if not integration.is_active and not only_removes(delivery):
        result = ProcessResult(
            DELIVERY_IGNORED,
            retry.DETAIL_DISABLED,
            reason=retry.REASON_DISABLED,
            clear_payload=delivery.event in MIRROR_EVENTS,
        )
    elif delivery.provider != integration.provider:
        # Queued before the provider changed: the payload is the old forge's
        # and names the old repository, so it is not read as the new one's.
        result = ProcessResult(
            DELIVERY_IGNORED,
            f"Received from {delivery.provider}; the integration now uses {integration.provider}.",
            clear_payload=delivery.event in MIRROR_EVENTS,
        )
    else:
        attempt_result, locked = await _attempt(session, delivery, integration)
        if locked is None or attempt_result is None:
            return attempt_result
        delivery, result = locked, attempt_result

    delivery.status = result.status
    delivery.detail = cut_detail(result.detail)
    delivery.reason = result.reason
    delivery.processed_at = utcnow()
    delivery.next_attempt_at = None
    if result.clear_payload:
        given_up = result.reason in retry.GIVEN_UP_REASONS
        delivery.payload = retry.what_is_left(delivery.payload) if given_up else None
    await session.flush()
    logger.info(
        "Repository delivery %d %s: %s",
        delivery_pk,
        result.status,
        result.detail,
        extra={
            "integration_id": integration_id,
            "delivery_id": forge_delivery_id,
            "event": delivery.event,
            "outcome": result.status,
        },
    )
    return result


async def _attempt(
    session: AsyncSession, delivery: RepositoryDelivery, integration: RepositoryIntegration
) -> tuple[ProcessResult | None, RepositoryDelivery | None]:
    """One try: count it (committed), lock the row again, run the handler in a savepoint.

    ``(result, row)`` with the row locked in the processing transaction when
    the handler returned or the tries are used up (no try is started then);
    ``(result, None)`` when the outcome is already
    recorded (a failure, a wait) or the row moved on (result None).
    """
    from specivo.services import repository_delivery_retry as retry
    from specivo.services.issue_mirror.rename import follow_rename

    delivery_pk, forge_delivery_id, integration_id = delivery.id, delivery.delivery_id, integration.id
    delivery_event = delivery.event
    if (gave_up := retry.exhausted(delivery)) is not None:
        return gave_up, delivery
    started = await retry.start_attempt(session, delivery)
    # The lock order stays the delivery row first: the handler's locks all come after it.
    again = (
        await session.execute(
            select(RepositoryDelivery)
            .where(RepositoryDelivery.id == delivery_pk, RepositoryDelivery.status == DELIVERY_ACCEPTED)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if again is None or again.attempts != started:
        return None, None
    # The handler runs in a savepoint, so a failure is undone while the row stays locked.
    handler = await session.begin_nested()
    try:
        renamed = await follow_rename(session, integration, again.payload or {}) if integration.is_active else None
        result = await _dispatch(session, integration, again)
        if renamed:
            result.detail = f"{renamed} {result.detail}"
        await handler.commit()
    except retry.DeliveryDeferred as wait:
        # Undo the work, then give the row back until the window opens (or drop it).
        await retry.undo_try(session, handler, wait)
        from specivo.services.issue_mirror.budget import wait_or_drop

        outcome = await wait_or_drop(session, delivery_pk, integration_id, delivery_event, wait)
        return ProcessResult(outcome.status, outcome.detail, reason=outcome.reason), None
    except Exception as exc:  # recorded on the delivery, never lost
        logger.exception(
            "Repository delivery %d failed",
            delivery_pk,
            extra={"integration_id": integration_id, "delivery_id": forge_delivery_id},
        )
        await retry.undo_try(session, handler, exc)
        outcome = await retry.record_failure(session, delivery_pk, exc, started=started, event=delivery_event)
        return ProcessResult(outcome.status, outcome.detail, reason=outcome.reason), None
    return result, again


async def _dispatch(
    session: AsyncSession, integration: RepositoryIntegration, delivery: RepositoryDelivery
) -> ProcessResult:
    """Process a delivery by the kind its provider gives the event."""
    event, payload = delivery.event, delivery.payload or {}
    from specivo.hooks import development as dev
    from specivo.services import repository_activity as activity

    kind = get_provider(integration.provider).event_kind(event)
    if kind in dev.MIRROR_KINDS:
        return await _mirror(session, integration, kind, delivery)
    if kind == dev.KIND_PULL_REQUEST:
        from specivo.services.repository_pull_requests import process_pull_request

        result: ProcessResult = await process_pull_request(session, integration, payload)
        # GitLab carries approvals on merge request events.
        reviews = get_provider(integration.provider).parse_reviews(event, payload)
        if reviews:
            changed, _reason = await activity.apply_reviews(session, integration, reviews)
            if changed:
                result.detail += f" {changed} review(s) recorded."
        return result
    if kind == dev.KIND_REVIEW:
        return await activity.process_review(session, integration, event, payload)
    if kind == dev.KIND_CI:
        return await activity.process_ci(session, integration, event, payload)
    if kind == dev.KIND_DEPLOYMENT:
        return await activity.process_deployment(session, integration, event, payload)
    if kind == dev.KIND_RELEASE:
        return await activity.process_release(session, integration, event, payload)
    if kind == dev.KIND_PUSH:
        return await _process_push(session, integration, payload)
    return ProcessResult(DELIVERY_IGNORED, f"Event {event} is not used by Specivo.")


async def _mirror(
    session: AsyncSession, integration: RepositoryIntegration, kind: str, delivery: RepositoryDelivery
) -> ProcessResult:
    """Hand a delivery to the issue mirror."""
    from specivo.hooks.development import KIND_ISSUE_COMMENT
    from specivo.services.issue_mirror.comments import process_comment_delivery
    from specivo.services.issue_mirror.processing import process_issue_delivery

    process = process_comment_delivery if kind == KIND_ISSUE_COMMENT else process_issue_delivery
    return await process(session, integration, delivery.payload or {}, received_at=delivery.received_at)


async def scope_project_keys(session: AsyncSession, integration: RepositoryIntegration) -> dict[str, int]:
    """Project key → project id for the projects references may resolve to.

    Next to each project's current key come the keys it had before a rename
    (``project_key_aliases``), so ``Fixes OLD-12`` still names its issue.
    """
    allowed = await _scope_projects(session, integration)
    if allowed:
        aliases = await session.execute(
            select(ProjectKeyAlias.old_key, ProjectKeyAlias.project_id).where(
                id_in(ProjectKeyAlias.project_id, set(allowed.values()))
            )
        )
        for old_key, project_id in aliases.all():
            allowed.setdefault(old_key, project_id)
    return allowed


async def _scope_projects(session: AsyncSession, integration: RepositoryIntegration) -> dict[str, int]:
    """Current project key → project id for the projects in the integration's scope."""
    root = await session.get(Project, integration.project_id)
    if root is None:  # pragma: no cover - the integration is deleted with its project
        return {}
    if integration.scope != SCOPE_PROJECT_AND_SUBPROJECTS:
        return {root.key: root.id}
    rows = await session.execute(
        select(Project.key, Project.id).where(
            or_(Project.id == root.id, Project.path.startswith(f"{root.path}.", autoescape=True))
        )
    )
    scope = {key: project_id for key, project_id in rows.all()}
    # A subproject counts only while whoever connected the repository (and an
    # agent's person) may manage it: one created later, or never managed by
    # them, never receives journals from a repository they chose.
    creator = await session.get(User, integration.created_by_id) if integration.created_by_id else None
    if creator is None or creator.status != "active":
        return {root.key: root.id}
    if await acting_principal.account_holds_admin(session, creator):
        return scope
    from specivo.services.permission_service import Permission

    return {
        key: project_id
        for key, project_id in scope.items()
        if project_id == root.id
        or await acting_principal.account_holds(session, creator, Permission.MANAGE_PROJECT, project_id)
    }


async def resolve_references(
    session: AsyncSession, pairs: Iterable[tuple[str, int]], scope: dict[str, int]
) -> dict[str, int]:
    """``KEY-N`` as written → issue id, for the references that name an issue in the scope.

    A reference names the issue that has it now; failing that, the issue that
    had it before moving (``issue_ref_aliases``); failing that, the issue
    with that number in a project renamed from ``KEY``
    (``project_key_aliases``). An issue outside the scope resolves to
    nothing, exactly like one that does not exist.
    """
    wanted = set(pairs)
    project_ids = set(scope.values())
    resolved: dict[str, int] = {}

    def unresolved() -> set[tuple[str, int]]:
        return {(key, number) for key, number in wanted if f"{key}-{number}" not in resolved}

    async def collect(stmt: Any) -> None:
        for issue_id, key, number in (await session.execute(stmt.where(id_in(Issue.project_id, project_ids)))).all():
            resolved.setdefault(f"{key}-{number}", issue_id)

    if not wanted or not project_ids:
        return resolved
    await collect(
        select(Issue.id, Issue.project_key, Issue.sequence_number).where(
            tuple_(Issue.project_key, Issue.sequence_number).in_(wanted)
        )
    )
    if remaining := unresolved():
        await collect(
            select(Issue.id, IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number)
            .join(Issue, Issue.id == IssueRefAlias.issue_id)
            .where(tuple_(IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number).in_(remaining))
        )
    if remaining := unresolved():
        await collect(
            select(Issue.id, ProjectKeyAlias.old_key, Issue.sequence_number)
            .join(ProjectKeyAlias, ProjectKeyAlias.project_id == Issue.project_id)
            .where(tuple_(ProjectKeyAlias.old_key, Issue.sequence_number).in_(remaining))
        )
    return resolved


def _commit_refs(commit: CommitData, branch_refs: Sequence[Ref], known_keys: frozenset[str]) -> dict[str, CommitRef]:
    """display key → reference; a reference in the message wins over the branch name.

    The message decides what the link means (its keyword and commands), but a
    key the branch name also carries stays ``branch_named``. ``Ignore KEY-1``
    in the message drops KEY-1 altogether, branch name included.
    """
    # Parse only what is stored: the message is capped before the parser sees it.
    message = commit.message[:REPOSITORY_COMMIT_MESSAGE_MAX_CHARS]
    ignored = extract_ignored(message, known_keys)
    refs: dict[str, CommitRef] = {
        r.display_key: CommitRef(r, "branch", True) for r in branch_refs if r.display_key not in ignored
    }
    for ref in extract_refs(message, known_keys):
        refs[ref.display_key] = CommitRef(ref, "message", ref.display_key in refs)
    return dict(list(refs.items())[:REPOSITORY_MAX_REFS_PER_COMMIT])


async def _matched_users(session: AsyncSession, emails: Iterable[str]) -> dict[str, int]:
    """:func:`email_lookup_key` of an email → user id, for real accounts whose email is verified."""
    wanted = {email_lookup_key(e) for e in emails if e and e.strip()}
    if not wanted:
        return {}
    rows = await session.execute(
        select(func.lower(User.email), User.id).where(
            func.lower(User.email).in_(wanted),
            User.email_verified_at.is_not(None),
            real_users_clause(),
        )
    )
    return {email: user_id for email, user_id in rows.all()}


async def _process_push(
    session: AsyncSession, integration: RepositoryIntegration, payload: dict[str, Any]
) -> ProcessResult:
    push = get_provider(integration.provider).parse_push(payload)
    if push.default_branch and push.default_branch != integration.default_branch:
        integration.default_branch = push.default_branch[:255]
    if push.tag is not None:
        from specivo.services.repository_activity import process_tag_push

        return await process_tag_push(session, integration, push)
    if push.branch is None:
        return ProcessResult(DELIVERY_IGNORED, f"Not a branch push ({push.ref or 'no ref'}).")
    if not push.commits:
        return ProcessResult(DELIVERY_PROCESSED, "No commits.")

    scope = await scope_project_keys(session, integration)
    known_keys = frozenset(scope)
    branch_refs = extract_branch_refs(push.branch, known_keys)
    referencing = [(c, refs) for c in push.commits if (refs := _commit_refs(c, branch_refs, known_keys))]
    if not referencing:
        return ProcessResult(DELIVERY_PROCESSED, f"{len(push.commits)} commit(s), no issue references.")

    new_links: list[tuple[int, int]] = []
    outcomes: list[tuple[str, str, str]] = []
    for start in range(0, len(referencing), REPOSITORY_COMMIT_BATCH):
        batch = referencing[start : start + REPOSITORY_COMMIT_BATCH]
        batch_links, batch_outcomes = await _link_batch(session, integration, push, batch, scope)
        new_links.extend(batch_links)
        outcomes.extend(batch_outcomes)

    linked_issues = len({issue_id for _commit_id, issue_id in new_links})
    detail = (
        f"{len(push.commits)} commit(s), {len(referencing)} with references; "
        f"{len(new_links)} new link(s) to {linked_issues} issue(s)."
    )
    if outcomes:
        from specivo.services.repository_commands import describe

        detail += " Commands: " + describe(outcomes) + "."
    return ProcessResult(DELIVERY_PROCESSED, detail, new_links)


async def _link_batch(
    session: AsyncSession,
    integration: RepositoryIntegration,
    push: PushEvent,
    batch: Sequence[tuple[CommitData, dict[str, CommitRef]]],
    scope: dict[str, int],
) -> tuple[list[tuple[int, int]], list[tuple[str, str, str]]]:
    """Store one batch of referencing commits and their links; journal the new links and run their commands.

    Returns the new (commit id, issue id) links and the command outcomes.
    """
    # Resolve references to issues in scope. A reference to a missing issue is dropped silently.
    pairs = {(cr.ref.key, cr.ref.number) for _c, refs in batch for cr in refs.values()}
    issue_ids = await resolve_references(session, pairs, scope)
    if not issue_ids:
        return [], []

    batch = [(c, refs) for c, refs in batch if any(k in issue_ids for k in refs)]
    commit_rows = await _store_commits(session, integration, push, batch)
    by_sha = {row.sha: row for row in commit_rows}
    refs_by_link = _refs_by_link(batch, issue_ids, by_sha)
    # A pair someone detached is never linked again, whoever redelivers the push.
    from specivo.services.repository_activity import ITEM_COMMIT, detached_pairs

    for pair in await detached_pairs(session, ITEM_COMMIT, refs_by_link):
        del refs_by_link[pair]
    if not refs_by_link:
        return [], []
    new_links = await _insert_links(session, refs_by_link)
    by_id = {row.id: row for row in commit_rows}
    fix_ready = _fix_ready(integration, push, refs_by_link, by_id)
    claimed = await _claim_fixes(session, fix_ready)
    if not new_links and not claimed:
        return [], []
    links = _link_work(new_links, claimed, fix_ready, refs_by_link, by_id)
    outcomes = await _record_links(session, integration, links)
    return new_links, outcomes


def _link_work(
    new_links: list[tuple[int, int]],
    claimed: set[tuple[int, int]],
    fix_ready: set[tuple[int, int]],
    refs_by_link: dict[tuple[int, int], CommitRef],
    by_id: dict[int, RepositoryCommit],
) -> list[_LinkWork]:
    """The new links, then the older links whose ``Fixes`` command this push claimed."""
    new = set(new_links)
    links = [
        _LinkWork(by_id[c], i, refs_by_link[(c, i)], new=True, fix=_fix_state((c, i), claimed, fix_ready))
        for c, i in new_links
    ]
    links += [_LinkWork(by_id[c], i, refs_by_link[(c, i)], new=False, fix="run") for c, i in sorted(claimed - new)]
    return links


async def _store_commits(
    session: AsyncSession,
    integration: RepositoryIntegration,
    push: PushEvent,
    batch: Sequence[tuple[CommitData, dict[str, CommitRef]]],
) -> Sequence[RepositoryCommit]:
    """Insert the batch's commits (a commit stored already is kept as it is) and return their rows."""
    users = await _matched_users(session, (c.author_email for c, _refs in batch))
    await session.execute(
        pg_insert(RepositoryCommit)
        .values(
            [
                {
                    "integration_id": integration.id,
                    "sha": c.sha,
                    "message": c.message[:REPOSITORY_COMMIT_MESSAGE_MAX_CHARS],
                    "url": c.url[:2048],
                    "author_name": c.author_name[:255],
                    "author_email": c.author_email[:255],
                    "matched_user_id": users.get(email_lookup_key(c.author_email)),
                    "committed_at": c.timestamp,
                    "branch": push.branch[:255] if push.branch else None,
                }
                for c, _refs in batch
            ]
        )
        .on_conflict_do_nothing(constraint="uq_repository_commits_integration_sha")
    )
    rows = await session.execute(
        select(RepositoryCommit).where(
            RepositoryCommit.integration_id == integration.id,
            RepositoryCommit.sha.in_([c.sha for c, _refs in batch]),
        )
    )
    return rows.scalars().all()


def _refs_by_link(
    batch: Sequence[tuple[CommitData, dict[str, CommitRef]]],
    issue_ids: dict[str, int],
    by_sha: dict[str, RepositoryCommit],
) -> dict[tuple[int, int], CommitRef]:
    """(commit id, issue id) → its reference; two references to one issue (old and current key) make one link."""
    refs_by_link: dict[tuple[int, int], CommitRef] = {}
    for c, refs in batch:
        for display_key, commit_ref in refs.items():
            if display_key in issue_ids:
                link = (by_sha[c.sha].id, issue_ids[display_key])
                refs_by_link[link] = _stronger(refs_by_link.get(link), commit_ref)
    return refs_by_link


async def _insert_links(session: AsyncSession, refs_by_link: dict[tuple[int, int], CommitRef]) -> list[tuple[int, int]]:
    """Insert the links not stored yet; returns the (commit id, issue id) pairs this call inserted."""
    inserted = await session.execute(
        pg_insert(IssueCommitLink)
        .values(
            [
                {
                    "commit_id": commit_id,
                    "issue_id": issue_id,
                    "source": cr.source,
                    "keyword": cr.ref.keyword if cr.source == "message" else None,
                }
                for (commit_id, issue_id), cr in refs_by_link.items()
            ]
        )
        .on_conflict_do_nothing()
        .returning(IssueCommitLink.commit_id, IssueCommitLink.issue_id)
    )
    return [(commit_id, issue_id) for commit_id, issue_id in inserted.all()]


def _fix_ready(
    integration: RepositoryIntegration,
    push: PushEvent,
    refs_by_link: dict[tuple[int, int], CommitRef],
    by_id: dict[int, RepositoryCommit],
) -> set[tuple[int, int]]:
    """The fixing links whose command may run.

    A fixing link runs its command the first time its commit is seen on the
    default branch: in this push, or because it was first pushed there.
    """
    on_default = push.branch is not None and push.branch == integration.default_branch
    return {
        link
        for link, cr in refs_by_link.items()
        if cr.source == "message"
        and cr.ref.keyword == "fixes"
        and (on_default or by_id[link[0]].branch == integration.default_branch)
    }


class _LinkWork(NamedTuple):
    """A (commit, issue) link to act on in this push.

    *new* links get their journal, metadata and time command; *fix* says what
    the ``Fixes`` command does: ``run``, ``wait`` (the commit is not on the
    default branch yet) or ``skip`` (it ran before).
    """

    commit: RepositoryCommit
    issue_id: int
    commit_ref: CommitRef
    new: bool
    fix: FixState


def _fix_state(link: tuple[int, int], claimed: set[tuple[int, int]], fix_ready: set[tuple[int, int]]) -> FixState:
    if link in claimed:
        return "run"
    # On the default branch but not claimed: another delivery ran it already.
    return "skip" if link in fix_ready else "wait"


async def _claim_fixes(session: AsyncSession, links: Iterable[tuple[int, int]]) -> set[tuple[int, int]]:
    """Mark the fixing links whose command has not run yet; returns the ones this call marked.

    The rows are locked in key order and re-checked after any wait, so of two
    deliveries carrying the same commit to the default branch (a redelivery,
    a replay after a force-push, a merge and a fast-forward) only one runs
    the command.
    """
    wanted = sorted(set(links))
    if not wanted:
        return set()
    pair = tuple_(IssueCommitLink.commit_id, IssueCommitLink.issue_id)
    rows = await session.execute(
        select(IssueCommitLink.commit_id, IssueCommitLink.issue_id)
        .where(
            pair.in_(wanted),
            IssueCommitLink.fix_ran_at.is_(None),
            IssueCommitLink.source == "message",
            IssueCommitLink.keyword == "fixes",
        )
        .order_by(IssueCommitLink.commit_id, IssueCommitLink.issue_id)
        .with_for_update()
    )
    claimed = {(commit_id, issue_id) for commit_id, issue_id in rows.all()}
    if claimed:
        await session.execute(
            update(IssueCommitLink)
            .where(pair.in_(sorted(claimed)))
            .values(fix_ran_at=utcnow())
            .execution_options(synchronize_session=False)
        )
    return claimed


def _stronger(current: CommitRef | None, other: CommitRef) -> CommitRef:
    """Merge two references to the same issue (its old and current key).

    The message wins over the branch name, commands add up, and the link
    stays ``branch_named`` if either reference was.
    """
    if current is None:
        return other
    branch_named = current.branch_named or other.branch_named
    if current.source != other.source:
        winner = current if current.source == "message" else other
        return winner._replace(branch_named=branch_named)
    ref, other_ref = current.ref, other.ref
    keyword: Keyword = "fixes" if "fixes" in (ref.keyword, other_ref.keyword) else "refs"
    hours = ref.hours if ref.hours is not None else other_ref.hours
    return CommitRef(Ref(ref.key, ref.number, keyword, hours), current.source, branch_named)


async def _record_links(
    session: AsyncSession,
    integration: RepositoryIntegration,
    links: Sequence[_LinkWork],
) -> list[tuple[str, str, str]]:
    """Journal, metadata and commands for the links a push acts on.

    For each new link: one ``$git`` journal; the SHA appended to the issue's
    metadata, and the branch too when its name references the issue (even if
    the message also does) and it is not the default branch. Then the commit
    commands of message references (see ``repository_commands``): time on new
    links only, ``Fixes`` as each link's *fix* says. Returns (issue key,
    command, outcome) for each command the links carried.
    """
    from specivo.services.journal_service import JournalService
    from specivo.services.repository_commands import run_commit_commands

    git_user = await get_git_user(session)
    journals = JournalService()
    issue_ids = sorted({work.issue_id for work in links})
    # Lock the issues in id order, so two pushes touching the same issues cannot deadlock.
    issues = {
        issue.id: issue
        for issue in (
            await session.execute(select(Issue).where(id_in(Issue.id, issue_ids)).order_by(Issue.id).with_for_update())
        )
        .scalars()
        .all()
    }
    shas_by_issue: dict[int, list[str]] = {}
    branches_by_issue: dict[int, list[str]] = {}
    for commit, issue_id, commit_ref, new, _fix in links:
        issue = issues.get(issue_id)
        # A link seen before has its journal and metadata; a missing issue was deleted meanwhile.
        if issue is None or not new:
            continue
        await journals.add_comment(session, issue, git_user, commit_journal_note(commit))
        shas_by_issue.setdefault(issue_id, []).append(commit.sha)
        if commit_ref.branch_named and commit.branch and commit.branch != integration.default_branch:
            branches_by_issue.setdefault(issue_id, []).append(commit.branch)
    for issue_id, shas in shas_by_issue.items():
        additions = {COMMITS_METADATA_KEY: shas}
        if branches_by_issue.get(issue_id):
            additions[BRANCHES_METADATA_KEY] = branches_by_issue[issue_id]
        append_metadata(issues[issue_id], additions)
    await session.flush()

    outcomes: list[tuple[str, str, str]] = []
    for commit, issue_id, commit_ref, new, fix in links:
        issue = issues.get(issue_id)
        if issue is None or commit_ref.source != "message":
            continue
        for command, outcome in await run_commit_commands(
            session,
            integration,
            commit,
            issue,
            commit_ref.ref,
            commit_label=commit_label(commit),
            fix=fix,
            log_time=new,
        ):
            outcomes.append((issue.display_key, command, outcome))
    if outcomes:
        logger.info(
            "Repository commit commands: %s",
            "; ".join(f"{key} {command}: {outcome}" for key, command, outcome in outcomes),
            extra={"integration_id": integration.id},
        )
    return outcomes


def append_metadata(issue: Issue, additions: dict[str, list[str]]) -> None:
    """Append values to list-valued metadata keys of *issue*, skipping ones already there.

    A key that holds something other than a list is left alone.
    """
    metadata = dict(issue.issue_metadata or {})
    changed = False
    for key, values in additions.items():
        merged = append_unique(metadata.get(key), values)
        if merged is not None and merged != metadata.get(key):
            metadata[key] = merged
            changed = True
    if changed:
        issue.issue_metadata = metadata


def append_unique(existing: Any, values: Iterable[str]) -> list[Any] | None:
    """*existing* (a list, or nothing) with *values* appended, skipping ones already there.

    None when *existing* is set but is not a list: the key holds something
    else, and it is left alone rather than overwritten.
    """
    if existing is None:
        existing = []
    elif not isinstance(existing, list):
        return None
    merged = list(existing)
    for value in values:
        if value not in merged:
            merged.append(value)
    return merged


_MARKDOWN_SPECIAL = str.maketrans({c: "\\" + c for c in "\\`*_{}[]<>()#+!|~"})


def md_text(value: str) -> str:
    """Plain text for a Markdown note: no links, emphasis or HTML from a commit author."""
    return value.translate(_MARKDOWN_SPECIAL)


def safe_url(url: str) -> str | None:
    if not url.startswith(("https://", "http://")):
        return None
    return quote(url, safe=":/?&=#%@+,;~-._!$'*")


def commit_label(commit: RepositoryCommit) -> str:
    """``commit [`abc1234`](url)``, safe for Markdown."""
    short = f"`{commit.short_sha}`"
    url = safe_url(commit.url)
    return f"commit [{short}]({url})" if url else f"commit {short}"


def commit_journal_note(commit: RepositoryCommit) -> str:
    """The journal text for a newly linked commit.

    ``Commit [`abc1234`](url) on `branch` by Author Name: first line``
    """
    short = f"`{commit.short_sha}`"
    url = safe_url(commit.url)
    parts = [f"Commit [{short}]({url})" if url else f"Commit {short}"]
    if commit.branch:
        parts.append(f"on `{commit.branch.replace('`', '')}`")
    if commit.author_name:
        parts.append(f"by {md_text(commit.author_name)}")
    first_line = commit.first_line
    if len(first_line) > _FIRST_LINE_MAX_CHARS:
        first_line = first_line[: _FIRST_LINE_MAX_CHARS - 1] + "…"
    return " ".join(parts) + (f": {md_text(first_line)}" if first_line else "")


# ---------------------------------------------------------------------------
# Sweeping and retention
# ---------------------------------------------------------------------------


async def purge_old_deliveries(session: AsyncSession) -> int:
    """Delete delivery log rows past the retention period, except accepted ones still waiting; returns how many."""
    cutoff = utcnow() - timedelta(days=REPOSITORY_DELIVERY_RETENTION_DAYS)
    result = await session.execute(
        delete(RepositoryDelivery).where(
            RepositoryDelivery.received_at < cutoff, RepositoryDelivery.status != DELIVERY_ACCEPTED
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)
