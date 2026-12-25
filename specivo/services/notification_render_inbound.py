"""Render the incoming mail health alerts: ``system`` rows about a mail source, failed messages or a probe.

The rows store ids only (``inbound_mail.health``). A reader who is no longer
an administrator sees "An item you can no longer access"; an administrator
sees the sentence and a link into Administration → Incoming mail. A source's
name is read now (a deleted source is named generically).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import notification_templates as tpl
from specivo.models.inbound_mail import MailSource
from specivo.models.notification import Notification, NotificationKind
from specivo.models.user import User
from specivo.services.inbound_mail.health import (
    FAILED_SUBJECT,
    PROBE_SUBJECT,
    SOURCE_FAILURES,
    SOURCE_SUBJECT,
    SUBJECT_TYPES,
)

if TYPE_CHECKING:
    from specivo.services.notification_render import NotificationView

#: Where the alerts link to.
SOURCES_URL = "/admin/incoming-mail/sources/"
MESSAGES_URL = "/admin/incoming-mail/messages/"
SUBJECT_TYPE = "admin"


def _subject(row: Notification) -> tuple[str, int] | None:
    if row.kind != NotificationKind.SYSTEM:
        return None
    subject = (row.data or {}).get("subject")
    if not isinstance(subject, dict) or subject.get("type") not in SUBJECT_TYPES or type(subject.get("id")) is not int:
        return None
    return str(subject["type"]), int(subject["id"])


async def source_names(session: AsyncSession, rows: Sequence[Notification]) -> dict[int, str]:
    """The names of the sources *rows* are about, read now."""
    ids = {found[1] for found in map(_subject, rows) if found is not None and found[0] == SOURCE_SUBJECT}
    if not ids:
        return {}
    found = await session.execute(select(MailSource.id, MailSource.name).where(MailSource.id.in_(ids)))
    return {source_id: name for source_id, name in found.all()}


def with_inbound(
    views: list[NotificationView], rows: Sequence[Notification], reader: User, names: dict[int, str]
) -> list[NotificationView]:
    """*views* with each incoming mail alert completed for *reader* (an administrator), or made inaccessible."""
    from specivo.services.api_key_scope import is_global_admin

    admin = is_global_admin(reader)
    return [_view(view, row, admin, names) for view, row in zip(views, rows, strict=True)]


def _view(view: NotificationView, row: Notification, admin: bool, names: dict[int, str]) -> NotificationView:
    from specivo.services.notification_render import SubjectView

    found = _subject(row)
    if found is None:
        return view
    view.project, view.actors, view.actor_count, view.changes = None, [], 0, []
    if not admin:
        view.accessible = False
        view.subject = None
        view.title = str(tpl.INACCESSIBLE_TITLE)
        return view
    kind, subject_id = found
    view.accessible = True
    if kind == SOURCE_SUBJECT:
        name = names.get(subject_id)
        view.title = (
            tpl.MAIL_SOURCE_FAILING.format(name=name, count=SOURCE_FAILURES)
            if name
            else tpl.MAIL_SOURCE_FAILING_UNNAMED.format(count=SOURCE_FAILURES)
        )
        url = SOURCES_URL
    elif kind == FAILED_SUBJECT:
        view.title = (
            tpl.INBOUND_FAILED_GROUPED.format(count=row.event_count)
            if row.event_count > 1
            else str(tpl.INBOUND_FAILED_SINGLE)
        )
        url = f"{MESSAGES_URL}?status=failed"
    else:  # PROBE_SUBJECT
        view.title = str(tpl.INBOUND_PROBE)
        url = f"{MESSAGES_URL}?reason=token_invalid"
    view.subject = SubjectView(ref=str(tpl.INCOMING_MAIL), title=view.title, url=url, type=SUBJECT_TYPE)
    return view


__all__ = ["FAILED_SUBJECT", "PROBE_SUBJECT", "SOURCE_SUBJECT", "source_names", "with_inbound"]
