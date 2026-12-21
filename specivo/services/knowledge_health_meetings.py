"""The knowledge health rule of meetings: ``action_item_without_issue``, and its subject type ``action_item``.

``action_item_without_issue``
    An action item of a meeting of the project that is open (not done, not
    dropped; with no issue, nothing else can close it), has no issue,
    and was recorded more than ``older_than_days`` (project setting
    ``knowledge_health``, default 3) days ago. The oldest first.

Who sees a finding: a reader who may open the item's meeting
(``meeting_visibility``, which for an agent means its person too; the
predicate is worked out with the reader's access, ``ReaderAccess.meeting_clause``),
in the same statement as the rule's ``LIMIT``, so rows and totals hold nothing of a
meeting the reader may not open. Every reader who sees the finding sees the
same facts (the item's own), so the fingerprint hashes them all.

The subject type ``action_item`` (dismissal column
``subject_action_item_id``): a ref ``action_item:ACME/12`` names item 12 of
project ACME; dismissing needs ``manage_meetings`` in the project. The
"on behalf of" guard checks the person against the project
(``item_scoped`` false), and the meeting read rule above already holds the
person to the meeting: a finding the person may not see is the 404 of a
missing one.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.core.i18n import gettext as _
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import STATUS_OPEN, MeetingActionItem
from specivo.services.entity_link_types import meeting_ref, meeting_url
from specivo.services.knowledge_health import (
    Finding,
    Rule,
    RuleContext,
    SubjectType,
    register_rule,
    register_subject_type,
)
from specivo.services.knowledge_health_rules import day, iso
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.services.knowledge_health_access import ReaderAccess

ACTION_ITEM = "action_item"
ACTION_ITEM_WITHOUT_ISSUE = "action_item_without_issue"
#: The longest item text a finding's title shows.
TITLE_MAX = 200

_REF = re.compile(r"^action_item:([A-Za-z][A-Za-z0-9_]*)/([1-9][0-9]{0,9})$")


def action_item_ref(project_key: str, item_id: int) -> str:
    """``action_item:ACME/12``."""
    return f"{ACTION_ITEM}:{project_key.upper()}/{item_id}"


async def _find(session: AsyncSession, project: Project, ref: str) -> int | None:
    match = _REF.match(ref.strip())
    if match is None or match.group(1).upper() != project.key.upper():
        return None
    return await session.scalar(
        select(MeetingActionItem.id).where(
            MeetingActionItem.id == int(match.group(2)), MeetingActionItem.project_id == project.id
        )
    )


async def _visible(session: AsyncSession, access: ReaderAccess, item_id: int) -> bool:
    found = await session.scalar(
        select(MeetingActionItem.id)
        .join(Meeting, Meeting.id == MeetingActionItem.meeting_id)
        .where(
            MeetingActionItem.id == item_id,
            MeetingActionItem.project_id == access.project.id,
            access.meeting_clause,
        )
    )
    return found is not None


async def action_item_without_issue(ctx: RuleContext) -> list[Finding]:
    """See the module docstring."""
    if ctx.skips(ACTION_ITEM):
        return []
    days = ctx.settings.action_item_without_issue.older_than_days
    stmt = (
        select(
            MeetingActionItem.id,
            MeetingActionItem.text,
            MeetingActionItem.created_at,
            Meeting.number,
        )
        .join(Meeting, Meeting.id == MeetingActionItem.meeting_id)
        .where(
            MeetingActionItem.project_id == ctx.project.id,
            MeetingActionItem.status == STATUS_OPEN,
            MeetingActionItem.issue_id.is_(None),
            MeetingActionItem.created_at <= ctx.now - timedelta(days=days),
            ctx.access.meeting_clause,
        )
        .order_by(MeetingActionItem.created_at, MeetingActionItem.id)
        .limit(ctx.cap)
    )
    only = ctx.only(ACTION_ITEM)
    if only is not None:
        stmt = stmt.where(MeetingActionItem.id == only)
    return [
        Finding(
            rule=ACTION_ITEM_WITHOUT_ISSUE,
            subject_type=ACTION_ITEM,
            subject_id=row.id,
            subject_ref=action_item_ref(ctx.project.key, row.id),
            title=row.text[:TITLE_MAX],
            reason=_("Open since %(day)s in %(meeting)s and no issue tracks it")
            % {"day": day(row.created_at), "meeting": meeting_ref(ctx.project.key, row.number)},
            facts={"created_at": iso(row.created_at)},
            subject_url=meeting_url(ctx.project.key, row.number) + "#sp-outcomes-items",
            detected_at=row.created_at,
        )
        for row in await ctx.fetch(stmt)
    ]


register_subject_type(
    SubjectType(
        ACTION_ITEM,
        "subject_action_item_id",
        Permission.MANAGE_MEETINGS,
        find=_find,
        visible=_visible,
        item_scoped=False,  # the guard's items are issues and pages; the meeting rule holds the person
    )
)
register_rule(Rule(ACTION_ITEM_WITHOUT_ISSUE, (ACTION_ITEM,), action_item_without_issue, applies=lambda _access: True))
