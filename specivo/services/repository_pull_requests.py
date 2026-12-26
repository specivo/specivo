"""Processing pull/merge request deliveries: store the request, link it to issues, run merge automation.

Called by :func:`specivo.services.repository_hooks.process_delivery` for an
accepted ``pull_request`` delivery (GitHub and Gitea/Forgejo
``pull_request``, GitLab ``Merge Request Hook``):

1. Parse the event with the provider adapter and refresh the default branch.
2. Find the in-scope issues the title, body and source branch reference
   (:func:`specivo.hooks.pull_requests.pull_request_links`).
3. Upsert the ``pull_requests`` row, unless the stored version is newer
   (:func:`specivo.hooks.pull_requests.is_newer`): events that arrive out of
   order never move the state backwards. A request that references nothing
   in scope and was never stored is not stored, unless it is merged: a later
   edit then finds it merged already.
4. Insert the links; a newly linked issue gets one ``$git`` journal, and the
   request URL and source branch appended to its ``pull_requests`` and
   ``branches`` metadata (no duplicates). Until the request is merged, each
   link's ``closing`` follows the current text: a reference that was dropped
   or lost its fixing keyword is no longer closing.
5. Only the merge event itself (closed and merged; GitLab ``merge``)
   qualifies links: those its own text references with a fixing keyword are
   marked ``merge_qualified_at``. Any other event that shows the request
   merged (an edit, a label) records the state and qualifies nothing, so a
   reference added by editing the text never qualifies. A merge event that
   arrives late, after a newer event already stored the request as merged,
   still qualifies its links without changing the stored request.
6. With ``ignore_external_pull_requests`` (the default), an event of a
   request from a fork or an outsider (``PullRequestEvent.external``) stops
   at step 1 and is logged ``ignored`` with ``external_pull_request``; the
   merge event is the exception, since only someone with write access
   merges.
7. A merge into the default branch with merge automation on moves each
   qualified link's issue once (``merge_handled_at``), while the issue's
   project is still in the integration's scope; see
   :mod:`specivo.services.repository_commands`.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.hooks.providers import PullRequestEvent, get_provider
from specivo.hooks.pull_requests import PullRequestLink, is_merge_event, is_newer, pull_request_links
from specivo.models.issue import Issue
from specivo.models.repository import (
    DELIVERY_IGNORED,
    DELIVERY_PROCESSED,
    PR_MERGED,
    IssuePullRequestLink,
    PullRequest,
    RepositoryIntegration,
)
from specivo.services import repository_commands as commands
from specivo.services.repository_delivery_result import ProcessResult

#: Issue metadata keys pull request URLs and branch names are appended to.
PULL_REQUESTS_METADATA_KEY = "pull_requests"
BRANCHES_METADATA_KEY = "branches"

_FIELD_MAX = {"url": 2048, "source_branch": 255, "target_branch": 255, "author_login": 255, "merged_by_login": 255}


def pr_label(provider: str, pr: PullRequest) -> str:
    """``Pull request [#7](url)``, or ``Merge request [!7](url)`` for GitLab, safe for Markdown."""
    from specivo.services.repository_hooks import safe_url

    noun, sigil = ("Merge request", "!") if provider == "gitlab" else ("Pull request", "#")
    url = safe_url(pr.url)
    number = f"{sigil}{pr.number}"
    return f"{noun} [{number}]({url})" if url else f"{noun} {number}"


def pr_journal_note(provider: str, pr: PullRequest) -> str:
    """The journal text for a newly linked pull request: ``Pull request [#7](url) by `login`: title``."""
    from specivo.services.repository_hooks import md_text

    note = pr_label(provider, pr)
    if pr.author_login:
        note += f" by `{pr.author_login.replace('`', '')}`"
    title = pr.title if len(pr.title) <= 200 else pr.title[:199] + "…"
    return note + (f": {md_text(title)}" if title else "")


def _values(event: PullRequestEvent) -> dict[str, Any]:
    values: dict[str, Any] = {
        "title": event.title,
        "url": event.url,
        "state": event.state,
        "source_branch": event.source_branch,
        "target_branch": event.target_branch,
        "author_login": event.author_login,
        "merged_by_login": event.merged_by_login,
        "merged_at": event.merged_at,
        "merge_commit_sha": event.merge_commit_sha,
        "provider_updated_at": event.updated_at,
    }
    for name, limit in _FIELD_MAX.items():
        if isinstance(values[name], str):
            values[name] = values[name][:limit]
    return values


async def _upsert(
    session: AsyncSession, integration: RepositoryIntegration, event: PullRequestEvent
) -> tuple[PullRequest, bool, str | None]:
    """The stored request, locked; whether *event* was applied to it; its state before (None when new)."""
    values = _values(event)
    inserted = (
        await session.execute(
            pg_insert(PullRequest)
            .values(integration_id=integration.id, provider=integration.provider, number=event.number, **values)
            .on_conflict_do_nothing(constraint="uq_pull_requests_integration_provider_number")
            .returning(PullRequest.id)
        )
    ).scalar_one_or_none()
    stmt = (
        select(PullRequest)
        .where(
            PullRequest.integration_id == integration.id,
            PullRequest.provider == integration.provider,
            PullRequest.number == event.number,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    pr = (await session.execute(stmt)).scalar_one()
    if inserted is not None:
        return pr, True, None
    previous = pr.state
    if not is_newer(pr.provider_updated_at, pr.state, event.updated_at, event.state):
        return pr, False, previous
    for name, value in values.items():
        # GitLab names the author only on the event that opened the request.
        if value is None and name in ("author_login", "merged_by_login", "merged_at", "merge_commit_sha"):
            continue
        setattr(pr, name, value)
    await session.flush()
    return pr, True, previous


async def _issues(
    session: AsyncSession, links: dict[str, PullRequestLink], scope: dict[str, int]
) -> dict[int, tuple[Issue, PullRequestLink]]:
    """Issue id → (locked issue, how the pull request references it), for the references in scope.

    An issue named twice (by its old and its current key) gets one entry,
    closing when either reference is.
    """
    from specivo.services.repository_hooks import resolve_references

    resolved = await resolve_references(session, {(link.key, link.number) for link in links.values()}, scope)
    if not resolved:
        return {}
    rows = await session.execute(
        select(Issue).where(Issue.id.in_(set(resolved.values()))).order_by(Issue.id).with_for_update()
    )
    by_id = {issue.id: issue for issue in rows.scalars().all()}
    issues: dict[int, tuple[Issue, PullRequestLink]] = {}
    for display_key, link in links.items():
        issue = by_id.get(resolved.get(display_key, 0))
        if issue is None:
            continue
        seen = issues.get(issue.id)
        if seen is not None and (seen[1].closing or not link.closing):
            continue
        issues[issue.id] = (issue, link)
    return issues


async def process_pull_request(session: AsyncSession, integration: RepositoryIntegration, payload: dict):
    """Process one accepted pull request delivery; returns a ``ProcessResult``."""
    from specivo.services.repository_hooks import get_git_user, scope_project_keys

    event = get_provider(integration.provider).parse_pull_request(payload)
    if event is None:
        return ProcessResult(DELIVERY_IGNORED, "The payload names no pull request.")
    if event.default_branch and event.default_branch != integration.default_branch:
        integration.default_branch = event.default_branch[:255]
    label = f"Pull request #{event.number}" if integration.provider != "gitlab" else f"Merge request !{event.number}"
    if _ignored_as_external(integration, event):
        return ProcessResult(
            DELIVERY_IGNORED, f"{label} ({event.state}) ignored: external_pull_request (from a fork or an outsider)."
        )

    scope = await scope_project_keys(session, integration)
    links = pull_request_links(event, frozenset(scope))
    exists = await session.scalar(
        select(PullRequest.id).where(
            PullRequest.integration_id == integration.id,
            PullRequest.provider == integration.provider,
            PullRequest.number == event.number,
        )
    )
    issues = await _issues(session, links, scope) if links else {}
    if exists is None and not issues and event.state != PR_MERGED:
        return ProcessResult(DELIVERY_PROCESSED, f"{label} ({event.state}) references no issue.")

    pr, applied, previous_state = await _upsert(session, integration, event)
    merge_event = is_merge_event(event) and pr.state == PR_MERGED
    if not applied and not merge_event:
        return ProcessResult(DELIVERY_PROCESSED, f"{label}: the event is older than the stored state; nothing changed.")

    existing = await _existing_links(session, pr)
    await _drop_detached(session, pr, issues)
    git_user = await get_git_user(session)
    new_count = await _link_new_issues(session, integration, pr, label, issues, existing, git_user)
    _update_closing(issues, existing, merged_before=previous_state == PR_MERGED, merge_event=merge_event)
    await session.flush()

    outcomes: list[tuple[str, str, str]] = []
    if commands.merge_applies(integration, pr):
        outcomes = await _merge_automation(session, integration, pr, existing, git_user, set(scope.values()))

    detail = f"{label} {pr.state}: {len(existing)} linked issue(s), {new_count} new."
    if outcomes:
        detail += " Merge automation: " + commands.describe(outcomes) + "."
    return ProcessResult(DELIVERY_PROCESSED, detail)


def _ignored_as_external(integration: RepositoryIntegration, event: PullRequestEvent) -> bool:
    """A request from a fork or an outsider is noise until someone with write access merges it."""
    ignore_external = commands.integration_settings(integration).ignore_external_pull_requests
    return bool(event.external and ignore_external and not is_merge_event(event))


async def _existing_links(session: AsyncSession, pr: PullRequest) -> dict[int, IssuePullRequestLink]:
    """Issue id → the request's stored link."""
    rows = await session.execute(select(IssuePullRequestLink).where(IssuePullRequestLink.pull_request_id == pr.id))
    return {link.issue_id: link for link in rows.scalars()}


async def _drop_detached(
    session: AsyncSession, pr: PullRequest, issues: dict[int, tuple[Issue, PullRequestLink]]
) -> None:
    """Remove from *issues* the pairs someone detached: they are never linked again."""
    from specivo.services.repository_activity import ITEM_PULL_REQUEST, detached_pairs

    for _pr_id, issue_id in await detached_pairs(session, ITEM_PULL_REQUEST, {(pr.id, i) for i in issues}):
        del issues[issue_id]


async def _link_new_issues(
    session: AsyncSession,
    integration: RepositoryIntegration,
    pr: PullRequest,
    label: str,
    issues: dict[int, tuple[Issue, PullRequestLink]],
    existing: dict[int, IssuePullRequestLink],
    git_user,
) -> int:
    """Link the issues not linked yet (journal and metadata each); returns how many were new.

    A link that exists already only gains ``closing``, never loses it here.
    """
    from specivo.services.journal_service import JournalService
    from specivo.services.repository_hooks import append_metadata

    journals = JournalService()
    new_count = 0
    for issue, link in issues.values():
        current = existing.get(issue.id)
        if current is not None:
            if link.closing and not current.closing:
                current.closing = True
            continue
        current = IssuePullRequestLink(
            pull_request_id=pr.id, issue_id=issue.id, source=link.source, closing=link.closing
        )
        session.add(current)
        existing[issue.id] = current
        new_count += 1
        await journals.add_comment(session, issue, git_user, pr_journal_note(integration.provider, pr))
        additions = {PULL_REQUESTS_METADATA_KEY: [pr.url or label]}
        if pr.source_branch:
            additions[BRANCHES_METADATA_KEY] = [pr.source_branch]
        append_metadata(issue, additions)
    return new_count


def _update_closing(
    issues: dict[int, tuple[Issue, PullRequestLink]],
    existing: dict[int, IssuePullRequestLink],
    *,
    merged_before: bool,
    merge_event: bool,
) -> None:
    """Set each link's ``closing`` and ``merge_qualified_at`` from the event's text."""
    closing_now = {issue_id: link.closing for issue_id, (_issue, link) in issues.items()}
    if not merged_before:
        # Before the merge, closing follows the text as it is now: a dropped
        # reference or keyword no longer counts.
        for issue_id, current in existing.items():
            current.closing = closing_now.get(issue_id, False)
    if merge_event:
        # The merge event's own text decides what automation may act on; an
        # edit, before or after it, never does.
        now = utcnow()
        for issue_id, closing in closing_now.items():
            if closing and existing[issue_id].merge_qualified_at is None:
                existing[issue_id].merge_qualified_at = now


async def _merge_automation(
    session: AsyncSession,
    integration: RepositoryIntegration,
    pr: PullRequest,
    links: dict[int, IssuePullRequestLink],
    git_user,
    scope_project_ids: set[int],
) -> list[tuple[str, str, str]]:
    pending = [
        link
        for link in links.values()
        if link.closing and link.merge_qualified_at is not None and link.merge_handled_at is None
    ]
    if not pending:
        return []
    issues = {
        issue.id: issue
        for issue in (
            await session.execute(
                select(Issue)
                .where(Issue.id.in_([link.issue_id for link in pending]))
                .order_by(Issue.id)
                .with_for_update()
            )
        ).scalars()
    }
    label = pr_label(integration.provider, pr)
    outcomes: list[tuple[str, str, str]] = []
    for link in sorted(pending, key=lambda item: item.issue_id):
        issue = issues.get(link.issue_id)
        if issue is None:  # pragma: no cover - deleted while processing
            continue
        if issue.project_id not in scope_project_ids:
            # The scope was narrowed since the link was made; left unhandled.
            outcomes.append((issue.display_key, "merge", "out_of_scope"))
            continue
        outcome = await commands.run_merge_automation(
            session, integration, pr, issue, git_user, pr_label=label, note=link.merge_refused_at is None
        )
        # A refusal is retried by a later delivery of the merge (after an
        # administrator grants the transition); anything final is not. The
        # issue gets its "could not move" note once, not on every retry.
        if outcome in (commands.MOVED, "already_closed", "already_in_status"):
            link.merge_handled_at = utcnow()
        elif commands.is_refusal(outcome) and link.merge_refused_at is None:
            link.merge_refused_at = utcnow()
        outcomes.append((issue.display_key, "merge", outcome))
    await session.flush()
    return outcomes
