"""What the issue page's ``liveIssue`` component needs.

The component (``frontend/js/components/live-issue.js``) subscribes to the
issue's topic and tells the reader that the issue changed with one notice, a
pill above the activity tabs: for new comments and history entries it loads
the activity; when a field, the title or the description changed it reloads
the page. A second notice says when the issue is gone. It changes nothing on
the page by itself.

Everything here comes from what the page already holds (the issue, its
project, the reader's preferences), so the page runs no extra query for it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.core.i18n import gettext as _
from specivo.web.boards import plural_forms

if TYPE_CHECKING:
    from specivo.models.issue import Issue
    from specivo.models.project import Project
    from specivo.models.user import User


def live_issue_config(reader: User, project: Project, issue: Issue) -> dict[str, Any] | None:
    """The component's settings, or None for an anonymous visitor (who gets no live updates)."""
    if reader.is_anonymous:
        return None
    from specivo.services.notification_preferences import live_announcements

    return {
        "topic": f"issue:{issue.display_key}",
        "project_url": f"/projects/{project.key}/",
        "announce": live_announcements(reader),
        "i18n": {
            "pill": plural_forms("%(num)s new update. Show", "%(num)s new updates. Show"),
            "pillUnknown": _("There may be new updates. Show"),
            "pillAnnounce": _("There are new updates on this issue."),
            "pillChanged": _("This issue was changed. Show the latest version"),
            "changedAnnounce": _(
                "This issue was changed by someone else. Use Show the latest version to reload the page."
            ),
            "reloaded": _("Showing the latest version of this issue."),
            "confirmActivity": _("You have an unsaved reply or comment edit. Load the new updates anyway and lose it?"),
            "confirmReload": _("You have unsaved changes on this page. Reload anyway and lose them?"),
        },
    }
