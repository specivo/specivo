"""The nightly orphan sweep: what soft references left behind, reported; drifted access, repaired.

No foreign key joins ``conv`` to core, so nothing in the database keeps the
two in step. Every core change that concerns a conversation calls the facade
in its own transaction (a meeting's roster, a project's delete); this sweep
finds what slipped past anyway (a row changed by hand, a delete outside the
application) and returns it as :class:`Finding` rows, which the core task
writes as audit events:

- ``project_gone``: a conversation whose project no longer exists (the
  ``ProjectFacts`` port knows no such project). Reported, not removed:
  ``purge_project`` is the delete, and a report every night until someone
  looks is the point.
- ``owner_gone``: a conversation whose owner (a meeting) no longer exists.
  Reported.
- ``member_user_gone``: a member row of a user who no longer exists (the
  ``People`` port). Reported; for a meeting the repair below removes it.
- ``access_repaired``: the conversation's ``access`` or its members of the
  owner's origin differ from what the owner says
  (:meth:`~specivo.conversations.policy.ConversationPolicy.expected_access`).
  Repaired toward the owner under the owner's and the conversation's row
  locks, and checked again under them, so a change that commits meanwhile is
  not taken for drift. A second run finds nothing.

The sweep reads conversations in batches by id and never loads passages.
Kinds without a policy (none yet) are checked for their project only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.conversations.policy import ExpectedAccess, policy_for
from specivo.conversations.services.conversation_service import lock, replace_members
from specivo.core.exceptions import NotFoundError

#: What a :class:`Finding` reports.
PROJECT_GONE = "project_gone"
OWNER_GONE = "owner_gone"
MEMBER_USER_GONE = "member_user_gone"
ACCESS_REPAIRED = "access_repaired"

_BATCH = 500


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing the sweep found: what, which conversation, and ids only (never text)."""

    finding: str
    conversation_id: int
    project_id: int
    kind: str
    details: dict[str, Any] = field(default_factory=dict)


async def sweep(session: AsyncSession, *, batch: int = _BATCH) -> list[Finding]:
    """Check every conversation; repair drifted access; the findings in conversation order (one transaction)."""
    findings: list[Finding] = []
    after: int | None = 0
    while after is not None:
        found, after = await sweep_batch(session, after=after, limit=batch)
        findings.extend(found)
    return findings


async def sweep_batch(session: AsyncSession, *, after: int, limit: int = _BATCH) -> tuple[list[Finding], int | None]:
    """Check up to *limit* conversations with an id after *after*: the findings, and the id to go on after.

    None instead of an id when no conversation was left. A caller that commits
    between batches holds a repair's row locks for one batch only.
    """
    rows = list(
        (
            await session.execute(
                select(Conversation).where(Conversation.id > after).order_by(Conversation.id).limit(limit)
            )
        ).scalars()
    )
    if not rows:
        return [], None
    return await _check_batch(session, rows), rows[-1].id


async def _check_batch(session: AsyncSession, conversations: Sequence[Conversation]) -> list[Finding]:
    known = await ports.facts().facts(session, {c.project_id for c in conversations})
    gone_users = await _gone_member_users(session, [c.id for c in conversations])
    findings: list[Finding] = []
    for conversation in conversations:
        if conversation.project_id not in known:
            findings.append(_finding(PROJECT_GONE, conversation))
            continue
        findings.extend(
            _finding(MEMBER_USER_GONE, conversation, user_id=user_id) for user_id in gone_users.get(conversation.id, [])
        )
        found = await _check_access(session, conversation)
        if found is not None:
            findings.append(found)
    return findings


async def _gone_member_users(session: AsyncSession, conversation_ids: list[int]) -> dict[int, list[int]]:
    """By conversation: the member user ids the ``People`` port no longer knows."""
    rows = (
        await session.execute(
            select(ConversationMember.conversation_id, ConversationMember.user_id)
            .where(ConversationMember.conversation_id.in_(conversation_ids))
            .order_by(ConversationMember.conversation_id, ConversationMember.user_id)
        )
    ).all()
    existing = await ports.people().existing_user_ids(session, {uid for _cid, uid in rows})
    gone: dict[int, list[int]] = {}
    for conversation_id, user_id in rows:
        if user_id not in existing:
            gone.setdefault(conversation_id, []).append(user_id)
    return gone


async def _check_access(session: AsyncSession, conversation: Conversation) -> Finding | None:
    try:
        policy = policy_for(conversation.kind)
    except KeyError:
        return None
    expected = await policy.expected_access(session, conversation)
    if expected is None:
        return _finding(OWNER_GONE, conversation)
    if await _same(session, conversation, expected):
        return None
    # Drift, or a change under way: decide again under the owner's and the conversation's locks.
    try:
        await policy.lock_owner(session, conversation)
        conversation = await lock(session, conversation)
    except NotFoundError:
        return _finding(OWNER_GONE, conversation)
    expected = await policy.expected_access(session, conversation)
    if expected is None:
        return _finding(OWNER_GONE, conversation)
    before = await _members(session, conversation.id, expected.origin)
    if conversation.access == expected.access and before == await _wanted(session, conversation.id, expected):
        return None
    access_before = conversation.access
    await replace_members(
        session, conversation.id, access=expected.access, origin=expected.origin, roles=expected.roles
    )
    return _finding(
        ACCESS_REPAIRED,
        conversation,
        access_before=access_before,
        access_after=expected.access,
        added=sorted(set(expected.roles) - set(before)),
        removed=sorted(set(before) - set(expected.roles)),
        role_changed=sorted(uid for uid in set(before) & set(expected.roles) if before[uid] != expected.roles[uid]),
    )


async def _same(session: AsyncSession, conversation: Conversation, expected: ExpectedAccess) -> bool:
    return conversation.access == expected.access and (
        await _members(session, conversation.id, expected.origin) == await _wanted(session, conversation.id, expected)
    )


async def _wanted(session: AsyncSession, conversation_id: int, expected: ExpectedAccess) -> dict[int, str]:
    """The members of the owner's origin there should be: a user who is a member by another origin keeps that row."""
    others = await session.scalars(
        select(ConversationMember.user_id).where(
            ConversationMember.conversation_id == conversation_id, ConversationMember.origin != expected.origin
        )
    )
    held = set(others)
    return {uid: role for uid, role in expected.roles.items() if uid not in held}


async def _members(session: AsyncSession, conversation_id: int, origin: str) -> dict[int, str]:
    rows = await session.execute(
        select(ConversationMember.user_id, ConversationMember.role).where(
            ConversationMember.conversation_id == conversation_id, ConversationMember.origin == origin
        )
    )
    return {uid: role for uid, role in rows.all()}


def _finding(finding: str, conversation: Conversation, **details: Any) -> Finding:
    return Finding(finding, conversation.id, conversation.project_id, conversation.kind, details)
