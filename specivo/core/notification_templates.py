"""Notification message templates: the single source of truth for all notification text.

Every string here is lazy: it is translated when it is formatted, in the
locale active at that moment. The renderer formats in-app sentences in the
reader's language; :mod:`specivo.services.notification_email` formats mail once
per recipient inside ``recipient_locale``.

Placeholders are named and always stand for a whole value (a name, a list of
names, a number), never for a piece of a sentence, so translators can reorder
them freely.

In-app sentences (:mod:`specivo.services.notification_render`):

- ``{actor}``: one person, ``{actors}``: a list of names already joined for the
  locale ("Maya, Ivan and Release bot"), ``{count}``: a number, ``{status}``:
  a status name.

Mail (:mod:`specivo.services.notification_email`):

- ``issue_key``: e.g. "ACME-15", ``issue_subject``: e.g. "Fix login bug",
  ``actor_name``: e.g. "John Doe".
"""

from __future__ import annotations

from typing import Any

from specivo.core.i18n import LazyString, ngettext
from specivo.core.i18n import gettext_lazy as _l


class LazyPlural:
    """A singular/plural pair translated with ``ngettext`` when it is formatted.

    ``format(count=n, ...)`` picks the form for *n* in the active locale and
    fills the named placeholders, ``count`` included.
    """

    __slots__ = ("singular", "plural")

    def __init__(self, singular: str, plural: str) -> None:
        self.singular = singular
        self.plural = plural

    def format(self, *, count: int, **kwargs: Any) -> str:
        return ngettext(self.singular, self.plural, count).format(count=count, **kwargs)

    def __repr__(self) -> str:
        return f"LazyPlural({self.singular!r}, {self.plural!r})"


def ngettext_lazy(singular: str, plural: str) -> LazyPlural:
    """A :class:`LazyPlural`; extracted for translation with the ``ngettext_lazy:1,2`` keyword."""
    return LazyPlural(singular, plural)


# ---------------------------------------------------------------------------
# Mail
# ---------------------------------------------------------------------------

# Issue email subjects are always "[{issue_key}] {issue_subject}" (see
# specivo.core.mail_headers), so a mail client threads every mail about one
# issue together; the *_EMAIL_LEAD line says what happened, first in the body.
# The *_IN_APP_TITLE strings are the payload title the e-mail channel falls
# back to; in-app items are rendered from the sentences below. A mail that
# covers several events of one notification starts with its *_GROUPED
# sentence below and lists each event with its *_EMAIL_LEAD line.

# --- Assignment ---
ASSIGNMENT_EMAIL_LEAD = _l("Assigned to you by {actor_name}")
ASSIGNMENT_IN_APP_TITLE = _l("[{issue_key}] Assigned to you by {actor_name}")

# --- New issue mirrored from a forge (the repository's notify list) ---
NEW_ISSUE_EMAIL_LEAD = _l("New issue, created by {actor_name}")
NEW_ISSUE_IN_APP_TITLE = _l("[{issue_key}] New issue, created by {actor_name}")
# The line under the subject of a mirrored issue's mail; {reporter} is the forge login, never a Specivo user.
MIRROR_EMAIL_NOTE = _l("Opened on {provider} by {reporter}, not a member of this instance: {url}")

# --- Issue updated (watcher) ---
ISSUE_UPDATED_EMAIL_LEAD = _l("Updated by {actor_name}")
ISSUE_UPDATED_IN_APP_TITLE = _l("[{issue_key}] Updated by {actor_name}")

# --- Comment ---
COMMENT_EMAIL_LEAD = _l("{actor_name} commented")
COMMENT_IN_APP_TITLE = _l("[{issue_key}] {actor_name} commented")

# --- Mention ---
MENTION_EMAIL_LEAD = _l("{actor_name} mentioned you")
MENTION_IN_APP_TITLE = _l("[{issue_key}] {actor_name} mentioned you")

# --- Link at the end of every issue mail ---
EMAIL_VIEW_ISSUE = _l("View issue")
EMAIL_VIEW_COMMENT = _l("View comment")
EMAIL_REPLY_FOOTER = _l("Reply to this e-mail to add a comment.")

# Reply-by-email feedback to the token owner.
INBOUND_NOTICE_SUBJECT = _l("Your reply by email")
INBOUND_NOTICE_TOKEN_EXPIRED = _l("Your reply address has expired.")
INBOUND_NOTICE_SENDER_MISMATCH = _l("Your reply was refused because it came from {sender}.")
INBOUND_NOTICE_SENDER_UNKNOWN = _l("Your reply was refused because it did not identify a single sender.")
INBOUND_NOTICE_AUTH_FAILED = _l("Your reply did not pass email authentication.")
INBOUND_NOTICE_FEATURE_OFF = _l("Reply by email is turned off.")
INBOUND_NOTICE_ISSUE_UNAVAILABLE = _l("The issue is no longer available to you.")
INBOUND_NOTICE_PERMISSION_DENIED = _l("You no longer have permission to comment on this issue.")
INBOUND_NOTICE_RATE_LIMITED = _l("You have reached the limit for replies by email.")
INBOUND_NOTICE_EMPTY_REPLY = _l("Your reply did not contain a comment or an accepted attachment.")
INBOUND_NOTICE_INVALID_CONTENT = _l("Your reply could not be added because its content was invalid.")
INBOUND_NOTICE_TOO_LARGE = _l("Your reply was too large to process.")
INBOUND_NOTICE_FAILED = _l("Your reply could not be processed, so please comment on the web.")
INBOUND_NOTICE_SKIPPED_ATTACHMENTS = _l("Your comment was added with the following attachments skipped.")

# Heads the list of files sent with a comment.
EMAIL_ATTACHED_FILES = _l("Attached files:")
# Closes a mail that covers more events than the notification still keeps.
EMAIL_EARLIER_EVENTS = ngettext_lazy(
    "{count} earlier event is not shown here.", "{count} earlier events are not shown here."
)

# --- Password reset ---
PASSWORD_RESET_EMAIL_SUBJECT = _l("Password reset request")


# ---------------------------------------------------------------------------
# In-app sentences: one event
# ---------------------------------------------------------------------------

MENTION_SINGLE = _l("{actor} mentioned you")
ASSIGNMENT_SINGLE = _l("{actor} assigned this to you")
NEW_ISSUE_SINGLE = _l("{actor} created this issue")
COMMENT_SINGLE = _l("{actor} commented")
REPLY_SINGLE = _l("{actor} replied to your comment")
STATUS_CHANGE_SINGLE = _l("{actor} changed the status to {status}")
# A status change whose new status the reader cannot be shown by name.
STATUS_CHANGE_SINGLE_UNNAMED = _l("{actor} changed the status")
ISSUE_CHANGE_SINGLE = _l("{actor} updated the issue")
# One row standing for a scheduling cascade: this issue and others moved together.
RESCHEDULED_WITH_OTHERS = ngettext_lazy(
    "{actor} rescheduled this and {count} other issue", "{actor} rescheduled this and {count} other issues"
)
SYSTEM_SINGLE = _l("System notice")
# A meeting the reader takes part in: they were added to it (or it was created with them), or it changed.
MEETING_ADDED_SINGLE = _l("{actor} added you to a meeting")
MEETING_CHANGED_SINGLE = _l("{actor} updated a meeting")
# A recurring series the reader authored was taken over: its next issues are created as the new author.
PATTERN_TAKEN_OVER_SINGLE = _l("{actor} took over a recurring series you authored")
# Incoming mail health alerts to administrators; {count} is ``inbound_mail.health.SOURCE_FAILURES``.
MAIL_SOURCE_FAILING = ngettext_lazy(
    "Mail source {name} failed {count} poll in a row", "Mail source {name} failed {count} polls in a row"
)
MAIL_SOURCE_FAILING_UNNAMED = ngettext_lazy(
    "A mail source failed {count} poll in a row", "A mail source failed {count} polls in a row"
)
INBOUND_FAILED_SINGLE = _l("An incoming message could not be processed")
INBOUND_FAILED_GROUPED = ngettext_lazy(
    "{count} incoming message could not be processed", "{count} incoming messages could not be processed"
)
INBOUND_PROBE = _l("Many replies with invalid reply addresses arrived: someone may be guessing them")
INCOMING_MAIL = _l("Incoming mail")

# ---------------------------------------------------------------------------
# In-app sentences: several events merged into one row
# ---------------------------------------------------------------------------

MENTION_GROUPED = ngettext_lazy("{count} mention by {actors}", "{count} mentions by {actors}")
ASSIGNMENT_GROUPED = ngettext_lazy(
    "Assigned to you {count} time by {actors}", "Assigned to you {count} times by {actors}"
)
NEW_ISSUE_GROUPED = ngettext_lazy("{count} new issue by {actors}", "{count} new issues by {actors}")
COMMENT_GROUPED = ngettext_lazy("{count} comment by {actors}", "{count} comments by {actors}")
REPLY_GROUPED = ngettext_lazy(
    "{count} reply to your comment by {actors}", "{count} replies to your comment by {actors}"
)
STATUS_CHANGE_GROUPED = ngettext_lazy("{count} status change by {actors}", "{count} status changes by {actors}")
ISSUE_CHANGE_GROUPED = ngettext_lazy("{count} change by {actors}", "{count} changes by {actors}")
SYSTEM_GROUPED = ngettext_lazy("{count} system notice", "{count} system notices")
MEETING_GROUPED = ngettext_lazy("{count} meeting update by {actors}", "{count} meeting updates by {actors}")
PATTERN_TAKEN_OVER_GROUPED = ngettext_lazy(
    "Your recurring series was taken over {count} time by {actors}",
    "Your recurring series was taken over {count} times by {actors}",
)

# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------

# An actor the reader may not see, or one that no longer exists.
SOMEONE = _l("Someone")
# The last item of a list of actors longer than the names shown, joined with
# them for the locale: "Maya, Lee and 2 others".
OTHER_ACTORS = ngettext_lazy("{count} other", "{count} others")
# Labels next to an actor that is not a person.
AGENT_LABEL = _l("AI agent")
AUTOMATION_LABEL = _l("Automation")

# ---------------------------------------------------------------------------
# A row the reader may no longer open
# ---------------------------------------------------------------------------

# Client requests of a chat; the chat is named next to the sentence.
REQUESTS_OVERDUE = ngettext_lazy("{count} client request is overdue", "{count} client requests are overdue")
REQUESTS_ASSIGNED = ngettext_lazy(
    "{count} client request is assigned to you", "{count} client requests are assigned to you"
)
#: ``{overdue}`` is the sentence of ``REQUESTS_OVERDUE``.
REQUESTS_ALSO_ASSIGNED = ngettext_lazy(
    "{overdue}, {count} more is assigned to you", "{overdue}, {count} more are assigned to you"
)
REQUESTS_SETTLED = _l("No client request waits for you any more")
REQUESTS_EMAIL_SUBJECT = _l("[{project}] Client requests overdue in {chat}")
REQUESTS_ASSIGNED_EMAIL_SUBJECT = _l("[{project}] Client requests assigned to you in {chat}")

INACCESSIBLE_TITLE = _l("An item you can no longer access")

# ---------------------------------------------------------------------------
# Kinds and reasons
# ---------------------------------------------------------------------------

KIND_LABELS: dict[str, LazyString] = {
    "mention": _l("Mention"),
    "assignment": _l("Assignment"),
    "new_issue": _l("New issue"),
    "comment": _l("Comment"),
    "status_change": _l("Status change"),
    "issue_change": _l("Issue change"),
    "meeting": _l("Meeting"),
    "conversation": _l("Conversation"),
    "system": _l("System"),
}

REASON_LABELS: dict[str, LazyString] = {
    "mentioned": _l("You were mentioned"),
    "assigned": _l("You are the assignee"),
    "mirrored": _l("You are told about this repository's new issues"),
    "reply": _l("Reply to your comment"),
    "author": _l("You created it"),
    "watching": _l("You are watching"),
    "participant": _l("You take part"),
    "request_escalated": _l("You manage conversations here, and a request waited twice its time"),
    "request_overdue": _l("You are responsible for this chat's requests"),
    "request_assigned": _l("A client request was assigned to you"),
    "administrator": _l("You are an administrator"),
}

# ---------------------------------------------------------------------------
# Field names in ``changes``
# ---------------------------------------------------------------------------

FIELD_LABELS: dict[str, LazyString] = {
    "status_id": _l("Status"),
    "assigned_to_id": _l("Assignee"),
    "priority_id": _l("Priority"),
    "tracker_id": _l("Tracker"),
    "category_id": _l("Category"),
    "fixed_version_id": _l("Version"),
    "sprint_id": _l("Sprint"),
    "project_id": _l("Project"),
    "parent_id": _l("Parent issue"),
    "subject": _l("Subject"),
    "description": _l("Description"),
    "is_private": _l("Private"),
    "start_date": _l("Start date"),
    "due_date": _l("Due date"),
    "done_ratio": _l("% Done"),
    "estimated_hours": _l("Estimated time"),
}

#: Names of the meeting fields a ``meeting`` row lists as changed.
MEETING_FIELD_LABELS: dict[str, LazyString] = {
    "title": _l("Title"),
    "starts_at": _l("Start"),
    "ends_at": _l("End"),
    "timezone": _l("Time zone"),
    "location": _l("Location"),
    "visibility": _l("Visibility"),
    "status": _l("Status"),
    "fixed_version_id": _l("Version"),
    "sprint_id": _l("Sprint"),
    "agenda": _l("Agenda"),
    "notes": _l("Notes"),
    "participants": _l("Participants"),
    "summary": _l("Summary"),
    "proposals": _l("Proposals"),
    "speech_transcript": _l("Transcript ready from the speech service"),
    "speech_playback": _l("Playback copy from the speech service"),
    "speech_failed": _l("Speech service job failed"),
}

#: The one-event sentence of each kind.
SINGLE: dict[str, LazyString] = {
    "mention": MENTION_SINGLE,
    "assignment": ASSIGNMENT_SINGLE,
    "new_issue": NEW_ISSUE_SINGLE,
    "comment": COMMENT_SINGLE,
    "status_change": STATUS_CHANGE_SINGLE,
    "issue_change": ISSUE_CHANGE_SINGLE,
    "meeting": MEETING_CHANGED_SINGLE,
    "conversation": REQUESTS_SETTLED,
    "system": SYSTEM_SINGLE,
}

#: The merged-row sentence of each kind.
GROUPED: dict[str, LazyPlural] = {
    "mention": MENTION_GROUPED,
    "assignment": ASSIGNMENT_GROUPED,
    "new_issue": NEW_ISSUE_GROUPED,
    "comment": COMMENT_GROUPED,
    "status_change": STATUS_CHANGE_GROUPED,
    "issue_change": ISSUE_CHANGE_GROUPED,
    "meeting": MEETING_GROUPED,
    "conversation": REQUESTS_OVERDUE,
    "system": SYSTEM_GROUPED,
}
