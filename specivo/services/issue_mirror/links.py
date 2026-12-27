"""The mirror link of an issue: where it came from, for the issue page, the REST answer, MCP and mail.

Every link is built from the stored host, repository and number (and the
reporter's checked login), never taken from a payload.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.hooks.providers import provider_label
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.services.issue_mirror.applied import differing_fields
from specivo.services.issue_mirror.text import issue_url, profile_url


@dataclass(frozen=True, slots=True)
class MirrorLink:
    provider: str  # "github"
    host: str  # "github.com"
    repo_full_name: str  # "owner/repo"
    number: int
    url: str  # https://<host>/<repo>/issues/<number>, built, never from the payload
    reporter_login: str | None
    reporter_url: str | None  # https://<host>/<login>, built
    state: str  # "linked" | "transferred" | "deleted_on_forge" | "issue_deleted"
    #: The fields whose newest forge value is not the issue's; only filled by :func:`mirror_link_for_issue`.
    differs: tuple[str, ...] = ()

    @property
    def ref(self) -> str:
        """``owner/repo#8``."""
        return f"{self.repo_full_name}#{self.number}"

    @property
    def provider_label(self) -> str:
        return provider_label(self.provider)


def _link(row: MirroredIssue, issue: Issue | None = None) -> MirrorLink:
    return MirrorLink(
        provider=row.provider,
        host=row.host,
        repo_full_name=row.repo_full_name,
        number=row.external_number,
        url=issue_url(row.host, row.repo_full_name, row.external_number),
        reporter_login=row.reporter_login,
        reporter_url=profile_url(row.host, row.reporter_login),
        state=row.link_state,
        differs=tuple(differing_fields(row.applied, issue)) if issue is not None else (),
    )


async def mirror_link_for_issue(session: AsyncSession, issue: Issue) -> MirrorLink | None:
    """The link of *issue* (one the viewer may already see; no further check), or None when it has none."""
    if issue.id is None:
        return None
    row = await session.scalar(select(MirroredIssue).where(MirroredIssue.issue_id == issue.id))
    return _link(row, issue) if row is not None else None


async def mirror_links_for_issues(session: AsyncSession, issue_ids: Iterable[int]) -> dict[int, MirrorLink]:
    """``{issue id: link}`` for the mirrored issues among *issue_ids*, in one query (lists)."""
    ids = list(dict.fromkeys(issue_ids))
    if not ids:
        return {}
    rows = await session.scalars(select(MirroredIssue).where(MirroredIssue.issue_id.in_(ids)))
    return {int(row.issue_id): _link(row) for row in rows if row.issue_id is not None}


async def origins_for_mail(session: AsyncSession, issue_ids: Iterable[int]) -> dict[int, tuple[str, str, str]]:
    """``{issue id: (provider label, reporter login, issue link)}`` for the notification mail."""
    links = await mirror_links_for_issues(session, issue_ids)
    return {
        issue_id: (link.provider_label, link.reporter_login or "unknown", link.url) for issue_id, link in links.items()
    }
