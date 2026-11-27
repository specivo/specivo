"""NotificationService — orchestrate multi-channel and in-app notifications for issue events."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterable, Sequence
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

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
)
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.notification import (
    Notification,
    NotificationKind,
    NotificationPreference,
    NotificationReason,
    category_for,
    event_entry,
    group_key,
)
from specivo.models.user import User
from specivo.services.channels.base import NotificationPayload
from specivo.services.channels.registry import get_all_channels
from specivo.services.issue_service import IssueService
from specivo.services.notification_store import (
    UPSERT_MERGED_DATA,
    NotificationFilter,
    NotificationStore,
    lock_groups,
)
from specivo.services.watcher_service import WatcherService

logger = logging.getLogger(__name__)


_EMAIL_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "_shared"
_email_env = Environment(
    loader=FileSystemLoader(str(_EMAIL_TEMPLATES_DIR)),
    # HTML bodies are escaped, plain-text (.txt) bodies are not.
    autoescape=select_autoescape(default_for_string=True),
)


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


# The channel keys a notification went to, by recipient user id.
Delivered = dict[int, set[str]]

# The kind of in-app row each 0.15.0 event type writes. Interim: the
# notification writer replaces these call sites with rows from domain events.
_EVENT_KINDS: dict[str, NotificationKind] = {
    "mention": NotificationKind.MENTION,
    "assignment": NotificationKind.ASSIGNMENT,
    "comment": NotificationKind.COMMENT,
    "status_change": NotificationKind.STATUS_CHANGE,
}


def kind_for_event(event_type: str) -> NotificationKind:
    """The notification kind of a 0.15.0 event type; anything else is an issue change."""
    return _EVENT_KINDS.get(event_type, NotificationKind.ISSUE_CHANGE)


def _reason_for(kind: NotificationKind, user_id: int, issue: Issue) -> NotificationReason:
    if kind == NotificationKind.MENTION:
        return NotificationReason.MENTIONED
    if kind == NotificationKind.ASSIGNMENT or user_id == issue.assigned_to_id:
        return NotificationReason.ASSIGNED
    if user_id == issue.author_id:
        return NotificationReason.AUTHOR
    return NotificationReason.WATCHING


class NotificationService:
    """Determine recipients and dispatch notifications via registered channels.

    Core rules:
    - **No self-notification**: the actor (who made the change) never receives
      a notification for their own action.
    - **Visibility**: only users who can see the issue when the notification
      is built receive it (``IssueService.users_who_can_view``).
    - **Dedup**: if a user qualifies via multiple channels (e.g. watcher AND
      assignee), they receive only one dispatch. Someone mentioned in a
      comment gets the mention instead of the comment notification, on every
      channel the mention used.
    - **Preferences**: ``NotificationPreference.channels`` JSONB can disable
      notifications per event type, optionally scoped to a project.
      No record = default enabled.
    - **Per recipient**: the payload is rendered for each recipient in their
      own language (their preference, else the instance default) and with
      times in their timezone, never in the actor's request locale.
    """

    def __init__(self) -> None:
        self._watcher_service = WatcherService()
        self._issue_service = IssueService()
        self._store = NotificationStore()

    # ------------------------------------------------------------------
    # Public notification methods
    # ------------------------------------------------------------------

    async def notify_issue_updated(
        self,
        session: AsyncSession,
        issue: Issue,
        actor: User,
        *,
        old_assignee_id: int | None,
        assigned_to_id: int | None,
        status_given: bool,
    ) -> None:
        """Notify after an issue edit, the same for every way of editing (REST, MCP).

        The new assignee hears about an assignment that changed; watchers hear
        about an edit that set the status.
        """
        if assigned_to_id is not None and assigned_to_id != old_assignee_id:
            await self.notify_assignment(
                session=session,
                issue=issue,
                old_assignee_id=old_assignee_id,
                new_assignee_id=assigned_to_id,
                actor=actor,
            )
        if status_given:
            await self.notify_watchers(session=session, issue=issue, event_type="status_change", actor=actor)

    async def notify_assignment(
        self,
        session: AsyncSession,
        issue: Issue,
        old_assignee_id: int | None,  # noqa: ARG002
        new_assignee_id: int | None,
        actor: User,
    ) -> None:
        """Notify the new assignee about the assignment change."""
        if new_assignee_id is None:
            return

        occurred_at = utcnow()
        for assignee in await self._recipients(session, issue, [new_assignee_id], actor):
            await self._notify(
                session,
                user=assignee,
                issue=issue,
                event_type="assignment",
                build=lambda user: self._build_assignment_payload(
                    issue=issue, actor=actor, recipient=user, occurred_at=occurred_at
                ),
            )

    async def notify_watchers(
        self,
        session: AsyncSession,
        issue: Issue,
        event_type: str,
        actor: User,
        *,
        exclude_user_ids: set[int] | None = None,
    ) -> None:
        """Notify all watchers of an issue about an event, excluding the actor."""
        watchers = await self._watcher_service.list_watchers(session, issue)
        skip = exclude_user_ids or set()
        candidates = [watcher.id for watcher in watchers if watcher.id not in skip]

        occurred_at = utcnow()
        for watcher_user in await self._recipients(session, issue, candidates, actor):
            await self._notify(
                session,
                user=watcher_user,
                issue=issue,
                event_type=event_type,
                build=lambda user: self._build_watcher_payload(
                    issue=issue, event_type=event_type, actor=actor, recipient=user, occurred_at=occurred_at
                ),
            )

    async def notify_comment(
        self,
        session: AsyncSession,
        issue: Issue,
        journal: Journal,
        actor: User,
        *,
        mentioned_user_ids: Iterable[int] = (),
        attachment_names: Sequence[str] = (),
    ) -> None:
        """Notify about a new comment: the people it mentions, then the assignee and the watchers.

        Each user hears about the comment once per channel. Someone who is
        mentioned and also watches (or is assigned) gets the mention; a channel
        their mention preferences turned off still carries the comment
        notification when their comment preferences allow it. The mail names
        *attachment_names*, the files sent with the comment.
        """
        occurred_at = utcnow()
        delivered = await self.notify_mentions(
            session,
            issue,
            journal,
            mentioned_user_ids,
            actor,
            occurred_at=occurred_at,
            attachment_names=attachment_names,
        )

        candidates = [issue.assigned_to_id] if issue.assigned_to_id else []
        candidates += [watcher.id for watcher in await self._watcher_service.list_watchers(session, issue)]

        for user in await self._recipients(session, issue, candidates, actor):
            await self._notify(
                session,
                user=user,
                issue=issue,
                event_type="comment",
                build=lambda recipient: self._build_comment_payload(
                    issue=issue,
                    journal=journal,
                    actor=actor,
                    recipient=recipient,
                    occurred_at=occurred_at,
                    attachment_names=attachment_names,
                ),
                skip_channels=delivered.get(user.id, set()),
                journal=journal,
            )

    async def notify_mentions(
        self,
        session: AsyncSession,
        issue: Issue,
        journal: Journal,
        user_ids: Iterable[int],
        actor: User,
        *,
        occurred_at: datetime | None = None,
        attachment_names: Sequence[str] = (),
    ) -> Delivered:
        """Tell the users in *user_ids* that *actor* mentioned them in *journal*.

        Only those who can see the issue now hear about it, never the actor,
        and each one's ``mention`` preferences decide the channels. Returns the
        channels used per user, so the comment notification can skip them.
        """
        when = occurred_at or utcnow()
        delivered: Delivered = {}
        for user in await self._recipients(session, issue, user_ids, actor):
            delivered[user.id] = await self._notify(
                session,
                user=user,
                issue=issue,
                event_type="mention",
                build=lambda recipient: self._build_mention_payload(
                    issue=issue,
                    journal=journal,
                    actor=actor,
                    recipient=recipient,
                    occurred_at=when,
                    attachment_names=attachment_names,
                ),
                journal=journal,
            )
        return delivered

    async def _notify(
        self,
        session: AsyncSession,
        *,
        user: User,
        issue: Issue,
        event_type: str,
        build: Callable[[User], NotificationPayload],
        skip_channels: Collection[str] = (),
        journal: Journal | None = None,
    ) -> set[str]:
        """Build the payload in *user*'s language, then dispatch it; returns the channels used."""
        with recipient_locale(user.language):
            payload = build(user)
        delivered: set[str] = await self._dispatch_to_channels(
            session,
            user=user,
            project_id=issue.project_id,
            event_type=event_type,
            payload=payload,
            skip_channels=skip_channels,
            reason=_reason_for(kind_for_event(event_type), user.id, issue),
            journal_id=journal.id if journal is not None else None,
        )
        return delivered

    async def _recipients(
        self, session: AsyncSession, issue: Issue, user_ids: Iterable[int], actor: User
    ) -> list[User]:
        """Return the users among *user_ids* to notify about *issue*, each once, in order.

        Drops the actor and everyone who cannot see the issue right now
        (``IssueService.users_who_can_view``), with one check for all of them.
        Watchers who lost access stay watchers and are notified again once
        their access comes back.
        """
        candidates = list(dict.fromkeys(user_id for user_id in user_ids if user_id != actor.id))
        if not candidates:
            return []
        return await self._issue_service.users_who_can_view(session, issue, candidates)

    # ------------------------------------------------------------------
    # In-app notifications (interim, until the notification writer)
    # ------------------------------------------------------------------

    async def create_notification(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        kind: str,
        reason: str,
        project_id: int | None,
        issue_id: int | None,
        actor_id: int | None,
        journal_id: int | None = None,
    ) -> int:
        """Write one in-app row for *user_id*; returns its id.

        Interim: the notification writer replaces this with rows written from
        domain events. An unread row of the same group absorbs the event
        (``INSERT ... ON CONFLICT`` on the unique partial index): the count
        goes up, the latest actor, journal and time win, and the event is
        merged into ``data`` (``UPSERT_MERGED_DATA``). The group's advisory
        lock (``lock_groups``) serialises this with mark unread and undone.
        """
        now = utcnow()
        key = group_key(kind, issue_id)
        await lock_groups(session, user_id, [key])
        event = event_entry(journal_id=journal_id, actor_id=actor_id, at=now)
        stmt = pg_insert(Notification).values(
            user_id=user_id,
            kind=kind,
            reason=reason,
            project_id=project_id,
            issue_id=issue_id,
            journal_id=journal_id,
            actor_id=actor_id,
            group_key=key,
            event_count=1,
            data={"events": [event], "actor_ids": [actor_id] if actor_id is not None else []},
            last_event_at=now,
        )
        upsert = stmt.on_conflict_do_update(
            index_elements=[Notification.user_id, Notification.group_key],
            index_where=Notification.read_at.is_(None) & Notification.done_at.is_(None),
            set_={
                "event_count": Notification.event_count + 1,
                "actor_id": stmt.excluded.actor_id,
                "journal_id": stmt.excluded.journal_id,
                "last_event_at": stmt.excluded.last_event_at,
                "data": UPSERT_MERGED_DATA,
                "updated_at": func.now(),
            },
        ).returning(Notification.id)
        notification_id = int((await session.execute(upsert)).scalar_one())
        logger.debug("Wrote in-app notification %s (%s) for user %s", notification_id, kind, user_id)
        return notification_id

    async def list_notifications(
        self,
        session: AsyncSession,
        user_id: int,
        *,
        unread_only: bool = False,
        limit: int = 25,
        cursor: str | None = None,
    ) -> tuple[list[Notification], str | None]:
        """One page of the user's inbox, newest first, and the cursor of the next page.

        Narrowed to the authenticating API key's project limit (``inbox_clause``).
        """
        page = await self._store.list_page(
            session,
            user_id,
            NotificationFilter(state="unread" if unread_only else "inbox"),
            cursor=cursor,
            limit=limit,
        )
        return page.items, page.next_cursor

    async def get_unread_count(self, session: AsyncSession, user_id: int) -> int:
        """Count unread notifications for a user."""
        return await self._store.unread_count(session, user_id)

    async def mark_read(
        self,
        session: AsyncSession,
        notification_id: int,
        user_id: int,
    ) -> Notification | None:
        """Mark a single notification as read. Returns None if it is not the user's."""
        notif = await self._store.get(session, user_id, notification_id)
        if notif is None:
            return None
        if notif.is_unread:
            await self._store.mark_read(session, user_id, [notification_id])
            await session.refresh(notif)
        return notif

    async def mark_all_read(self, session: AsyncSession, user_id: int) -> int:
        """Mark all unread notifications as read for a user. Returns count."""
        return await self._store.apply(session, user_id, "read", filters=NotificationFilter(state="unread"))

    # ------------------------------------------------------------------
    # Channel dispatch
    # ------------------------------------------------------------------

    async def _dispatch_to_channels(
        self,
        session: AsyncSession,
        *,
        user: User,
        project_id: int,
        event_type: str,
        payload: NotificationPayload,
        skip_channels: Collection[str] = (),
        reason: str = NotificationReason.WATCHING,
        journal_id: int | None = None,
    ) -> set[str]:
        """Dispatch a notification to all enabled and configured channels for a user.

        Channels in *skip_channels* (``"in_app"`` included) are left out.
        The in-app row gets the kind of *event_type* and *reason*. Returns the
        keys of the channels the notification went to.
        """
        delivered: set[str] = set()
        prefs = await self._get_prefs(session, user.id, project_id, event_type)

        # In-app (not a channel — direct DB write)
        if "in_app" not in skip_channels and self._is_channel_enabled(prefs, "in_app"):
            await self.create_notification(
                session,
                user_id=user.id,
                kind=kind_for_event(payload.event_type),
                reason=reason,
                project_id=payload.project_id,
                issue_id=payload.entity_id,
                actor_id=payload.actor_id,
                journal_id=journal_id,
            )
            delivered.add("in_app")

        # External channels
        for key, channel in get_all_channels().items():
            if key in skip_channels or not self._is_channel_enabled(prefs, key):
                continue

            # Email config is special-cased from User.email
            if key == "email":
                user_config: dict = {"email": user.email}
            else:
                user_config = {}  # Future: load from NotificationChannelConfig

            if not channel.is_configured_for_user(user_config):
                continue
            try:
                channel.dispatch(payload, user_config)
            except Exception:
                logger.exception("Failed to dispatch %s notification to user %s", key, user.id)
            else:
                delivered.add(key)
        return delivered

    # ------------------------------------------------------------------
    # Payload builders
    #
    # Called inside ``recipient_locale``: the lazy templates translate into
    # the active locale, which is then the recipient's.
    # ------------------------------------------------------------------

    def _build_assignment_payload(
        self,
        *,
        issue: Issue,
        actor: User,
        recipient: User | None = None,
        occurred_at: datetime | None = None,
    ) -> NotificationPayload:
        return self._build_issue_payload(
            event_type="assignment",
            issue=issue,
            actor=actor,
            recipient=recipient,
            occurred_at=occurred_at,
            lead=ASSIGNMENT_EMAIL_LEAD,
            title=ASSIGNMENT_IN_APP_TITLE,
        )

    def _build_watcher_payload(
        self,
        *,
        issue: Issue,
        event_type: str,
        actor: User,
        recipient: User | None = None,
        occurred_at: datetime | None = None,
    ) -> NotificationPayload:
        return self._build_issue_payload(
            event_type=event_type,
            issue=issue,
            actor=actor,
            recipient=recipient,
            occurred_at=occurred_at,
            lead=ISSUE_UPDATED_EMAIL_LEAD,
            title=ISSUE_UPDATED_IN_APP_TITLE,
        )

    def _build_comment_payload(
        self,
        *,
        issue: Issue,
        journal: Journal,
        actor: User,
        recipient: User | None = None,
        occurred_at: datetime | None = None,
        attachment_names: Sequence[str] = (),
    ) -> NotificationPayload:
        return self._build_issue_payload(
            event_type="comment",
            issue=issue,
            actor=actor,
            recipient=recipient,
            occurred_at=occurred_at,
            lead=COMMENT_EMAIL_LEAD,
            title=COMMENT_IN_APP_TITLE,
            journal=journal,
            attachment_names=attachment_names,
        )

    def _build_mention_payload(
        self,
        *,
        issue: Issue,
        journal: Journal,
        actor: User,
        recipient: User | None = None,
        occurred_at: datetime | None = None,
        attachment_names: Sequence[str] = (),
    ) -> NotificationPayload:
        return self._build_issue_payload(
            event_type="mention",
            issue=issue,
            actor=actor,
            recipient=recipient,
            occurred_at=occurred_at,
            lead=MENTION_EMAIL_LEAD,
            title=MENTION_IN_APP_TITLE,
            journal=journal,
            attachment_names=attachment_names,
        )

    def _build_issue_payload(
        self,
        *,
        event_type: str,
        issue: Issue,
        actor: User,
        recipient: User | None,
        occurred_at: datetime | None,
        lead: LazyString,
        title: LazyString,
        journal: Journal | None = None,
        attachment_names: Sequence[str] = (),
    ) -> NotificationPayload:
        """One recipient's notification about *issue*: in-app title and body, and the mail.

        Everything user-supplied (subject, comment, names) goes into the HTML
        through the autoescaping template; the plain-text part is rendered from
        its own template. The mail links to the issue, or to the comment when
        there is one.
        """
        ctx = {
            "issue_key": issue.display_key,
            "issue_subject": issue.subject,
            "actor_name": actor.display_name,
        }
        event_text = str(lead.format(**ctx))
        comment_text = journal.notes if journal is not None else None
        url = issue_url(issue.display_key, journal.id if journal is not None else None)
        mail = {
            **ctx,
            "lead": event_text,
            "occurred_at": format_datetime_for(
                occurred_at or utcnow(), getattr(recipient, "timezone", None), get_locale()
            ),
            "comment_text": comment_text,
            "attachment_names": list(attachment_names),
            "attachments_label": str(EMAIL_ATTACHED_FILES),
            "url": url,
            "link_label": str(EMAIL_VIEW_COMMENT if journal is not None else EMAIL_VIEW_ISSUE),
        }
        return NotificationPayload(
            event_type=event_type,
            entity_type="issue",
            entity_id=issue.id,
            project_id=issue.project_id,
            project_key=issue.display_key.split("-")[0],
            actor_name=actor.display_name,
            actor_id=actor.id,
            title=str(title.format(**ctx)),
            # The in-app body under the title: the comment (or, for one made of
            # files alone, their names), else the issue subject.
            body_plain=(comment_text or ", ".join(attachment_names)) if journal is not None else issue.subject,
            body_html=_render_email("issue_event.html", **mail),
            body_text=_render_email("issue_event.txt", **mail),
            issue_key=issue.display_key,
            issue_subject=issue.subject,
            comment_text=comment_text,
            entity_url=url,
            event_text=event_text,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_channel_enabled(self, prefs: dict, channel_key: str) -> bool:
        """Check if a channel is enabled. Missing key = enabled (default-on)."""
        return bool(prefs.get(channel_key, True))

    async def _get_prefs(
        self,
        session: AsyncSession,
        user_id: int,
        project_id: int,
        event_type: str,
    ) -> dict:
        """Resolve the channels of the preference category *event_type* belongs to.

        Returns ``{"in_app": bool, "email": bool}`` from the preference row, or
        an empty dict when there is none (every channel enabled).

        Lookup order:
        1. Project-specific preference for (user, project, category)
        2. Global preference for (user, None, category)
        3. Default: {} (all enabled)

        Interim: the preferences issue brings the per-category defaults.
        """
        category = category_for(kind_for_event(event_type))
        for project_clause in (
            NotificationPreference.project_id == project_id,
            NotificationPreference.project_id.is_(None),
        ):
            result = await session.execute(
                select(NotificationPreference).where(
                    NotificationPreference.user_id == user_id,
                    project_clause,
                    NotificationPreference.category == category,
                )
            )
            pref = result.scalar_one_or_none()
            if pref is not None:
                return {"in_app": pref.in_app, "email": pref.email}
        return {}
