"""The issue page's activity feed: which page of journals to show, read one page at a time.

Shared by the page (``specivo.web.pages.issues``) and the htmx partial that
reloads the feed (``specivo.web.partials.issues``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.services.journal_service import JournalService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.user import User

_journal_svc = JournalService()


def _activity_per_page(user: User) -> int:
    """The reader's activity page size (their preference when it is one of the offered sizes)."""
    from specivo.core.constants import ACTIVITY_DEFAULT_PER_PAGE, ACTIVITY_PER_PAGE_KEY, ACTIVITY_PER_PAGE_OPTIONS

    per_page = user.preferences.get(ACTIVITY_PER_PAGE_KEY, ACTIVITY_DEFAULT_PER_PAGE)
    return per_page if per_page in ACTIVITY_PER_PAGE_OPTIONS else ACTIVITY_DEFAULT_PER_PAGE


async def activity_window(db: AsyncSession, user: User, issue: Issue, activity_page: int | None) -> dict[str, Any]:
    """The page of the activity feed to show, with the paging values the template needs.

    Only that page is read (``JournalService.page_for_issue``). When the
    caller does not pin a page, or pins one past the end, it is the LAST one:
    that's where the newest journal entry lives in the ascending feed. The
    description editor's save() does window.location.reload() with no query
    params, so without this default the user would land on page 1 (oldest
    entries) and conclude that history was not updated.
    """
    from specivo.core.constants import ACTIVITY_PER_PAGE_OPTIONS

    per_page = _activity_per_page(user)
    page = await _journal_svc.page_for_issue(
        db,
        issue.id,
        per_page=per_page,
        page=activity_page,
        include_private=await _journal_svc.can_view_private_notes(db, user, issue.project_id),
        own_private_of=user.id,
    )
    return {
        "journals": page.journals,
        "activity_page": page.page,
        "activity_per_page": per_page,
        "activity_total_pages": page.total_pages,
        "activity_total": page.total,
        "activity_per_page_options": ACTIVITY_PER_PAGE_OPTIONS,
        "newest_journal_at": page.newest_at,
        # The live indicator compares against it after a reconnect (live-issue.js).
        "newest_journal_id": page.newest_id,
    }
