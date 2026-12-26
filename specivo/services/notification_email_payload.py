"""Render one recipient's issue notification for the e-mail channel."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape

from specivo.core import notification_templates as tpl
from specivo.core.app_url import public_url
from specivo.core.i18n import LazyString, format_datetime_for, get_locale
from specivo.models.notification import NotificationKind, NotificationReason
from specivo.services.channels.base import NotificationPayload

_EMAIL_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "_shared"
_email_env = Environment(
    loader=FileSystemLoader(str(_EMAIL_TEMPLATES_DIR)),
    # HTML bodies are escaped, plain-text (.txt) bodies are not.
    autoescape=select_autoescape(default_for_string=True),
)

#: The lead line and the payload title of each kind; anything else reads "Updated by".
_TEXTS: dict[str, tuple[LazyString, LazyString]] = {
    NotificationKind.MENTION: (tpl.MENTION_EMAIL_LEAD, tpl.MENTION_IN_APP_TITLE),
    NotificationKind.ASSIGNMENT: (tpl.ASSIGNMENT_EMAIL_LEAD, tpl.ASSIGNMENT_IN_APP_TITLE),
    NotificationKind.NEW_ISSUE: (tpl.NEW_ISSUE_EMAIL_LEAD, tpl.NEW_ISSUE_IN_APP_TITLE),
    NotificationKind.COMMENT: (tpl.COMMENT_EMAIL_LEAD, tpl.COMMENT_IN_APP_TITLE),
}


def issue_url(issue_key: str, journal_id: int | None = None) -> str | None:
    """The public link to an issue, or to one of its comments, built from ``APP_URL``.

    ``None`` when ``APP_URL`` has no host (see ``specivo.core.app_url.public_url``).
    """
    anchor = f"#journal-{int(journal_id)}" if journal_id is not None else ""
    return public_url(f"/issue/{quote(issue_key, safe='')}/{anchor}")


@dataclass(slots=True)
class MailEvent:
    """One event of a mail. ``comment_text`` is set (possibly empty) when the event is a comment."""

    actor_name: str | None
    occurred_at: datetime
    journal_id: int | None = None
    comment_text: str | None = None
    attachment_names: list[str] = field(default_factory=list)

    @property
    def has_comment(self) -> bool:
        return self.journal_id is not None and self.comment_text is not None


@dataclass(slots=True)
class IssueMail:
    """One recipient's mail about one notification row: the events not mailed yet, oldest first.

    ``kind`` picks the lead line and the ``X-Specivo-Event`` header.
    ``event_count`` is the number of new events, which may exceed the events
    the row still keeps (``omitted`` is the difference). ``actor_names`` are
    the names of the new events' actors the recipient may see, newest first;
    ``hidden_actors`` counts the others.
    """

    kind: str
    reason: str
    to_email: str
    timezone: str | None
    issue_id: int
    issue_key: str
    issue_subject: str
    project_id: int
    actor_id: int | None
    events: list[MailEvent]
    event_count: int = 1
    actor_names: list[str] = field(default_factory=list)
    hidden_actors: int = 0
    reply_token: str | None = field(default=None, repr=False)
    reply_address_template: str = ""
    #: Where a mirrored issue came from and who opened it there (forge login and link, built by Specivo).
    mirror: tuple[str, str, str] | None = None

    @property
    def first_comment(self) -> MailEvent | None:
        return next((event for event in self.events if event.has_comment), None)

    @property
    def omitted(self) -> int:
        return max(0, self.event_count - len(self.events))


def render_email(template_name: str, **context: object) -> str:
    """Render an email body from a Jinja2 template in ``_shared/email/``."""
    template = _email_env.get_template(f"email/{template_name}")
    return template.render(**context)


def _event_lead(kind: str, actor_name: str | None) -> str:
    lead, _title = _TEXTS.get(kind, (tpl.ISSUE_UPDATED_EMAIL_LEAD, tpl.ISSUE_UPDATED_IN_APP_TITLE))
    return str(lead.format(actor_name=actor_name or str(tpl.SOMEONE)))


def _grouped_lead(mail: IssueMail) -> str:
    from specivo.services.notification_render import join_names

    reply = mail.kind == NotificationKind.COMMENT and mail.reason == NotificationReason.REPLY
    grouped = tpl.REPLY_GROUPED if reply else tpl.GROUPED.get(mail.kind, tpl.ISSUE_CHANGE_GROUPED)
    return grouped.format(count=mail.event_count, actors=join_names(mail.actor_names, mail.hidden_actors))


def _event_template(event: MailEvent, kind: str, timezone: str | None, locale: str) -> dict[str, object]:
    return {
        "lead": _event_lead(kind, event.actor_name),
        "occurred_at": format_datetime_for(event.occurred_at, timezone, locale),
        "comment_text": event.comment_text if event.has_comment else None,
        "attachment_names": event.attachment_names if event.has_comment else [],
    }


def _mirror_note(mirror: tuple[str, str, str] | None) -> str | None:
    if mirror is None:
        return None
    provider, reporter, url = mirror
    return str(tpl.MIRROR_EMAIL_NOTE.format(provider=provider, reporter=reporter, url=url))


def build_payload(mail: IssueMail) -> NotificationPayload:
    """The channel payload of *mail*, rendered in the active locale (wrap in ``recipient_locale``).

    One event reads as the single event mail always has: what happened, when,
    the issue, the comment and its files, a link. Several events start with
    the grouped sentence and list each event. Everything user-supplied goes
    into the HTML through the autoescaping template; the plain-text part is
    rendered from its own template. The mail links to the first new comment
    when there is one, else to the issue.
    """
    if not mail.events:
        raise ValueError("a mail needs at least one event")
    latest = mail.events[-1]
    single = len(mail.events) == 1 and mail.omitted == 0
    lead = _event_lead(mail.kind, latest.actor_name) if single else _grouped_lead(mail)
    locale = get_locale()
    first_comment = mail.first_comment
    url = issue_url(mail.issue_key, first_comment.journal_id if first_comment is not None else None)
    actor_name = latest.actor_name or str(tpl.SOMEONE)
    ctx = {"issue_key": mail.issue_key, "issue_subject": mail.issue_subject, "actor_name": actor_name}
    body = {
        "issue_key": mail.issue_key,
        "issue_subject": mail.issue_subject,
        "lead": lead,
        "occurred_at": format_datetime_for(latest.occurred_at, mail.timezone, locale),
        "events": [_event_template(e, mail.kind, mail.timezone, locale) for e in mail.events],
        "reply_footer": str(tpl.EMAIL_REPLY_FOOTER) if mail.reply_token else None,
        "several": not single,
        "omitted": tpl.EMAIL_EARLIER_EVENTS.format(count=mail.omitted) if mail.omitted else None,
        "attachments_label": str(tpl.EMAIL_ATTACHED_FILES),
        "mirror_note": _mirror_note(mail.mirror),
        "url": url,
        "link_label": str(tpl.EMAIL_VIEW_COMMENT if first_comment is not None else tpl.EMAIL_VIEW_ISSUE),
    }
    _lead, title = _TEXTS.get(mail.kind, (tpl.ISSUE_UPDATED_EMAIL_LEAD, tpl.ISSUE_UPDATED_IN_APP_TITLE))
    comments = [e for e in mail.events if e.has_comment]
    last_comment = comments[-1] if comments else None
    if last_comment is not None:
        body_plain = last_comment.comment_text or ", ".join(last_comment.attachment_names)
    else:
        body_plain = mail.issue_subject
    return NotificationPayload(
        event_type=str(mail.kind),
        entity_type="issue",
        entity_id=mail.issue_id,
        project_id=mail.project_id,
        project_key=mail.issue_key.split("-")[0],
        actor_name=actor_name,
        actor_id=mail.actor_id or 0,
        title=str(title.format(**ctx)),
        body_plain=body_plain,
        body_html=render_email("issue_event.html", **body),
        body_text=render_email("issue_event.txt", **body),
        issue_key=mail.issue_key,
        issue_subject=mail.issue_subject,
        comment_text=last_comment.comment_text if last_comment is not None else None,
        entity_url=url,
        event_text=lead,
        reply_token=mail.reply_token,
        reply_address_template=mail.reply_address_template,
    )
