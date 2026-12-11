"""Attachments, commits and pull requests for the ref check tests (service, REST and MCP).

``add_leaves`` puts, into a ``meeting_world`` world with an ``open`` issue and
a ``private`` one (private to the author):

- files on the open issue, on the private issue, on a wiki page, on an open
  comment and a private note of the open issue, on a wiki comment and on a
  meeting (a recording);
- a repository commit linked to each issue, and a SHA in each issue's
  ``commits`` metadata that no repository knows;
- a pull request linked to each issue.

Hidden and missing refs come in pairs (``MISSING_*``) of the same shape.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.journal import Journal
from specivo.models.meeting import Meeting
from specivo.models.repository import IssueCommitLink, IssuePullRequestLink, PullRequest, RepositoryCommit
from specivo.models.wiki import WikiPage
from specivo.services.wiki_service import WikiService
from tests.fixtures.forge_hooks import make_integration
from tests.integration.meeting_world import World

SHA_OPEN = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SHA_PRIVATE = "b2c3d4e5f60718293a4b5c6d7e8f901234567890"
#: Written into the issues' ``commits`` metadata only; no repository knows them.
SHA_TYPED_OPEN = "c3d4e5f60718293a4b5c6d7e8f90123456789012"
SHA_TYPED_PRIVATE = "d4e5f60718293a4b5c6d7e8f9012345678901234"
COMMITTED_AT = datetime(2026, 11, 20, 9, 30, tzinfo=UTC)

MISSING_ATTACHMENT = "attachment:987654"
MISSING_COMMIT = "commit:e5f60718293a"
MISSING_PR = "pr:987654"


@dataclasses.dataclass
class Leaves:
    on_issue: Attachment
    on_private_issue: Attachment
    on_page: Attachment
    on_comment: Attachment
    on_private_note: Attachment
    on_wiki_comment: Attachment
    recording: Attachment
    pr_open: PullRequest
    pr_private: PullRequest
    page: WikiPage

    def ref(self, name: str) -> str:
        """``attachment:<id>`` of the file *name*, or ``pr:<id>`` of ``pr_open`` / ``pr_private``."""
        item = getattr(self, name)
        return f"pr:{item.id}" if isinstance(item, PullRequest) else f"attachment:{item.id}"


def _file(world: World, container_type: str, container_id: int, name: str) -> Attachment:
    return Attachment(
        container_type=container_type,
        container_id=container_id,
        filename=f"{name}.txt",
        disk_filename=f"{world.prefix.lower()}-leaf-{name}",
        filesize=1,
        author_id=world.user("author").id,
    )


async def add_leaves(db: AsyncSession, world: World, meeting: Meeting) -> Leaves:
    """Add the files, commits and pull requests of the module docstring; *meeting* gets the recording."""
    open_issue, private_issue = world.issues["open"], world.issues["private"]
    author = world.user("author")
    page, _content = await WikiService().create_page(db, world.project.id, "Leaf Notes", "Body", author)
    comment = Journal(issue_id=open_issue.id, project_id=world.project.id, user_id=author.id, notes="Open", sequence=11)
    note = Journal(
        issue_id=open_issue.id,
        project_id=world.project.id,
        user_id=author.id,
        notes="Private",
        sequence=12,
        is_private=True,
    )
    wiki_comment = Journal(
        wiki_page_id=page.id, project_id=world.project.id, user_id=author.id, notes="On the page", sequence=11
    )
    db.add_all([comment, note, wiki_comment])
    await db.flush()
    files = {
        "on_issue": _file(world, "Issue", open_issue.id, "open"),
        "on_private_issue": _file(world, "Issue", private_issue.id, "private"),
        "on_page": _file(world, "WikiPage", page.id, "page"),
        "on_comment": _file(world, "Journal", comment.id, "comment"),
        "on_private_note": _file(world, "Journal", note.id, "note"),
        "on_wiki_comment": _file(world, "Journal", wiki_comment.id, "wiki-comment"),
        "recording": _file(world, MEETING_CONTAINER, meeting.id, "recording"),
    }
    db.add_all(files.values())

    integration = await make_integration(db, world.project, repo=f"acme/{world.prefix.lower()}-leaves")
    commits = [
        RepositoryCommit(
            integration_id=integration.id,
            sha=sha,
            message="Ship it",
            url=f"https://forge.example.com/acme/commit/{sha}",
            committed_at=COMMITTED_AT,
        )
        for sha in (SHA_OPEN, SHA_PRIVATE)
    ]
    prs = [
        PullRequest(
            integration_id=integration.id,
            provider="github",
            number=number,
            title="Ship it",
            state="open",
            url=f"https://forge.example.com/acme/pull/{number}",
        )
        for number in (41, 42)
    ]
    db.add_all([*commits, *prs])
    await db.flush()
    for commit, pr, issue in zip(commits, prs, (open_issue, private_issue), strict=True):
        db.add(IssueCommitLink(commit_id=commit.id, issue_id=issue.id, source="message"))
        db.add(IssuePullRequestLink(pull_request_id=pr.id, issue_id=issue.id, source="branch"))
    open_issue.issue_metadata = {"commits": [SHA_TYPED_OPEN.upper()]}
    private_issue.issue_metadata = {"commits": SHA_TYPED_PRIVATE}
    await db.commit()
    return Leaves(**files, pr_open=prs[0], pr_private=prs[1], page=page)
