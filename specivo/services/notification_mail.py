"""Notification e-mail, queued by the notification writer and sent after commit.

Interim: until mail is driven from the notification rows by a sweeper, the
writer hands every row whose e-mail channel is on to :func:`queue_mail`, which
sends one mail per recipient and event right after the outermost commit, as
0.15.0 did per event. A rollback sends nothing.

What the mail needs is copied from the issue, the journal and the actor when
the row is written (:class:`IssueMail`); the body is rendered after commit, in
the recipient's language and timezone, so files attached to a comment later in
the same transaction are still named (:func:`note_attachment`). Rendering
reads nothing from the database.

The queue follows :mod:`specivo.realtime.publisher`: a list in
``session.info``, an ``after_commit`` listener that waits for the outermost
commit, and ``after_soft_rollback`` that drops the whole queue or the part
queued inside a rolled-back savepoint.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.app_url import public_url
from specivo.core.i18n import LazyString, format_datetime_for, get_locale, recipient_locale
from specivo.core.notification_templates import (
    ASSIGNMENT_EMAIL_LEAD,
    ASSIGNMENT_IN_APP_TITLE,
    COMMENT_EMAIL_LEAD,
    COMMENT_IN_APP_TITLE,
    EMAIL_ATTACHED_FILES,
    EMAIL_VIEW_COMMENT,
    EMAIL_VIEW_ISSUE,
    ISSUE_UPDATED_EMAIL_LEAD,
    ISSUE_UPDATED_IN_APP_TITLE,
    MENTION_EMAIL_LEAD,
    MENTION_IN_APP_TITLE,
    SOMEONE,
)
from specivo.models.notification import NotificationKind
from specivo.services.channels.base import NotificationPayload
from specivo.services.channels.registry import get_channel

logger = logging.getLogger(__name__)

#: ``session.info`` key: mails queued by this transaction.
_PENDING_KEY = "notification_mail_pending"
#: ``session.info`` key: savepoint -> length of the queue when it began.
_MARKS_KEY = "notification_mail_savepoint_marks"

_EMAIL_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "_shared"
_email_env = Environment(
    loader=FileSystemLoader(str(_EMAIL_TEMPLATES_DIR)),
    # HTML bodies are escaped, plain-text (.txt) bodies are not.
    autoescape=select_autoescape(default_for_string=True),
)

#: The lead line and the payload title of each kind; anything else reads "Updated by".
_TEXTS: dict[str, tuple[LazyString, LazyString]] = {
    NotificationKind.MENTION: (MENTION_EMAIL_LEAD, MENTION_IN_APP_TITLE),
    NotificationKind.ASSIGNMENT: (ASSIGNMENT_EMAIL_LEAD, ASSIGNMENT_IN_APP_TITLE),
    NotificationKind.COMMENT: (COMMENT_EMAIL_LEAD, COMMENT_IN_APP_TITLE),
}


def _render_email(template_name: str, **context: object) -> str:
    """Render an email body from a Jinja2 template in ``_shared/email/``."""
    template = _email_env.get_template(f"email/{template_name}")
    return template.render(**context)


def issue_url(issue_key: str, journal_id: int | None = None) -> str | None:
    """The public link to an issue, or to one of its comments, built from ``APP_URL``.

    ``None`` when ``APP_URL`` has no host (see ``specivo.core.app_url.public_url``).
    """
    anchor = f"#journal-{int(journal_id)}" if journal_id is not None else ""
    return public_url(f"/issue/{quote(issue_key, safe='')}/{anchor}")


@dataclass(slots=True)
class IssueMail:
    """One recipient's mail about one event, as plain values copied when the row was written.

    ``kind`` is the notification kind; it picks the lead line and the
    ``X-Specivo-Event`` header. ``comment_text`` and ``journal_id`` are set
    when the event has a comment (the mail then links to it).
    """

    kind: str
    to_email: str
    language: str | None
    timezone: str | None
    issue_id: int
    issue_key: str
    issue_subject: str
    project_id: int
    actor_id: int | None
    actor_name: str | None
    occurred_at: datetime
    journal_id: int | None = None
    comment_text: str | None = None
    attachment_names: list[str] = field(default_factory=list)


def build_payload(mail: IssueMail) -> NotificationPayload:
    """The channel payload of *mail*, rendered in the active locale (wrap in ``recipient_locale``).

    Everything user-supplied (subject, comment, names) goes into the HTML
    through the autoescaping template; the plain-text part is rendered from
    its own template. The mail links to the issue, or to the comment when
    there is one.
    """
    lead, title = _TEXTS.get(mail.kind, (ISSUE_UPDATED_EMAIL_LEAD, ISSUE_UPDATED_IN_APP_TITLE))
    actor_name = mail.actor_name or str(SOMEONE)
    ctx = {"issue_key": mail.issue_key, "issue_subject": mail.issue_subject, "actor_name": actor_name}
    event_text = str(lead.format(**ctx))
    has_comment = mail.journal_id is not None and mail.comment_text is not None
    url = issue_url(mail.issue_key, mail.journal_id if has_comment else None)
    body = {
        **ctx,
        "lead": event_text,
        "occurred_at": format_datetime_for(mail.occurred_at, mail.timezone, get_locale()),
        "comment_text": mail.comment_text,
        "attachment_names": list(mail.attachment_names),
        "attachments_label": str(EMAIL_ATTACHED_FILES),
        "url": url,
        "link_label": str(EMAIL_VIEW_COMMENT if has_comment else EMAIL_VIEW_ISSUE),
    }
    return NotificationPayload(
        event_type=str(mail.kind),
        entity_type="issue",
        entity_id=mail.issue_id,
        project_id=mail.project_id,
        project_key=mail.issue_key.split("-")[0],
        actor_name=actor_name,
        actor_id=mail.actor_id or 0,
        title=str(title.format(**ctx)),
        body_plain=(mail.comment_text or ", ".join(mail.attachment_names)) if has_comment else mail.issue_subject,
        body_html=_render_email("issue_event.html", **body),
        body_text=_render_email("issue_event.txt", **body),
        issue_key=mail.issue_key,
        issue_subject=mail.issue_subject,
        comment_text=mail.comment_text,
        entity_url=url,
        event_text=event_text,
    )


def queue_mail(session: AsyncSession | Session, mail: IssueMail) -> None:
    """Send *mail* once the outermost transaction of *session* commits; drop it on rollback."""
    session.info.setdefault(_PENDING_KEY, []).append(mail)


def note_attachment(session: AsyncSession | Session, journal_id: int, filename: str) -> None:
    """Name *filename* in the mails queued in this transaction for the comment *journal_id*."""
    for mail in session.info.get(_PENDING_KEY) or ():
        if mail.journal_id == journal_id and mail.comment_text is not None and filename not in mail.attachment_names:
            mail.attachment_names.append(filename)


def send(mails: list[IssueMail]) -> None:
    """Render and hand each mail to the e-mail channel. Never raises."""
    channel = get_channel("email")
    if channel is None:
        return
    for mail in mails:
        try:
            with recipient_locale(mail.language):
                payload = build_payload(mail)
            config = {"email": mail.to_email}
            if channel.is_configured_for_user(config):
                channel.dispatch(payload, config)
        except Exception:  # a mail problem never fails a commit that already happened
            logger.exception("Could not queue the notification mail for issue %s", mail.issue_key)


# ---------------------------------------------------------------------------
# Session listeners
# ---------------------------------------------------------------------------


@sa_event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        # A savepoint release: nothing is committed yet.
        return
    pending: list[IssueMail] | None = session.info.pop(_PENDING_KEY, None)
    if pending:
        send(pending)


@sa_event.listens_for(Session, "after_transaction_create")
def _after_transaction_create(session: Session, transaction: Any) -> None:
    if transaction.nested:
        pending = session.info.get(_PENDING_KEY)
        session.info.setdefault(_MARKS_KEY, {})[transaction] = len(pending) if pending else 0


@sa_event.listens_for(Session, "after_soft_rollback")
def _after_soft_rollback(session: Session, previous_transaction: Any) -> None:
    if previous_transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)
        session.info.pop(_MARKS_KEY, None)
        return
    marks: dict[Any, int] | None = session.info.get(_MARKS_KEY)
    mark = marks.pop(previous_transaction, None) if marks else None
    if mark is not None:
        pending = session.info.get(_PENDING_KEY)
        if pending is not None:
            del pending[mark:]


@sa_event.listens_for(Session, "after_transaction_end")
def _after_transaction_end(session: Session, transaction: Any) -> None:
    if transaction.parent is None:
        session.info.pop(_MARKS_KEY, None)
