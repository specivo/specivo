"""factory_boy factory for the Notification model."""

from __future__ import annotations

import factory

from specivo.core.utils import utcnow
from specivo.models.notification import Notification, event_entry, group_key


class NotificationFactory(factory.Factory):
    """Builds Notification rows.

    ``user_id``, ``project_id`` and ``issue_id`` must be real ids; the group key
    and the ``data`` document follow from the kind, the issue, the actor and
    the journal unless they are given. Unread by default.

    Usage::

        row = NotificationFactory.build(
            user_id=user.id, project_id=project.id, issue_id=issue.id, actor_id=actor.id, kind="comment"
        )
        db_session.add(row)
        await db_session.flush()
    """

    class Meta:
        model = Notification

    user_id = 1
    kind = "comment"
    reason = "watching"
    project_id = 1
    issue_id = 1
    journal_id = None
    actor_id = None
    event_count = 1
    read_at = None
    done_at = None
    last_event_at = factory.LazyFunction(utcnow)
    email_due_at = None
    emailed_event_count = 0
    group_key = factory.LazyAttribute(lambda o: group_key(o.kind, o.issue_id))
    data = factory.LazyAttribute(
        lambda o: {
            "events": [event_entry(journal_id=o.journal_id, actor_id=o.actor_id, at=o.last_event_at)],
            "actor_ids": [o.actor_id] if o.actor_id is not None else [],
        }
    )
