"""The issue-key rule of passage links: an issue key said in a meeting links the passage to that issue.

:func:`link_issue_keys` makes the rule links of a conversation (origin ``rule``,
detail ``issue_key``, type ``discussed``) equal what its passage texts say now:

- **What is a key.** The pattern of the Markdown autolinker
  (``markdown_service.find_issue_ref_candidates``): an upper-case project
  key, a hyphen and a number, standing as a word: "ACME-17." and
  "(ACME-17)" match, "XACME-17" is the key ``XACME-17`` (another project),
  and lower-case "acme-17" is not a key, exactly as in an issue's text. At
  most :data:`MAX_KEYS_PER_PASSAGE` distinct keys of one passage are read.
- **What it resolves to.** The issue the key names now, a ref it had before
  a move, or its number under a project's old key
  (``entity_link_store.resolve_issue_keys``, as for text links), **in the
  meeting's own project**. A key of no issue, or of an issue of another
  project, makes nothing: the rule runs for nobody in particular, and a
  quote on an issue shows the meeting's words inline, so whoever may write
  a transcript must not be able to put words on issues of projects they may
  not even see. Such keys are linked by hand, with the target's checks.
  Who may see the issue is decided when a link is read: a meeting reader
  sees a link only to an issue they may see, and a reader of the issue sees
  the quote only when they may open the meeting.
- **Rejected stays rejected.** A rejected rule link keeps its row
  (``rejected_at``), and the unique index (passage, type, target) keeps the
  rule from making it again. A link someone made by hand to the same issue
  blocks it the same way.
- **Follows the text.** A rule link whose key is no longer in the passage
  goes, unless someone confirmed or rejected it.

Idempotent: a second run changes nothing. The rule runs as the task
``link_passages``, under the conversation's row lock (every edit holds it) so
it never interleaves with an edit, autonomously (no person asked for it):
over the whole transcript after
an import, over the passages changed after a review change (a split or merge
moves rule links itself, ``passage_link_hooks``).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import and_, delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.conversations.policy import policy_for
from specivo.conversations.services.conversation_service import lock
from specivo.core.exceptions import NotFoundError
from specivo.models.issue import Issue
from specivo.models.passage_link import LINK_DISCUSSED, RULE_ISSUE_KEY, PassageLink
from specivo.models.provenance import ORIGIN_RULE
from specivo.services.entity_link_store import resolve_issue_keys
from specivo.services.markdown_service import find_issue_ref_candidates
from specivo.services.provenance import stamp

#: Distinct keys read from one passage; the rest of a passage listing hundreds of keys is not linked.
MAX_KEYS_PER_PASSAGE = 50
_INSERT_BATCH = 500
#: Passages read per query.
_SCAN_BATCH = 500


def keys_in(text: str) -> list[str]:
    """The distinct issue keys of *text* the rule reads, sorted, at most :data:`MAX_KEYS_PER_PASSAGE`."""
    return sorted(find_issue_ref_candidates(text))[:MAX_KEYS_PER_PASSAGE]


#: One passage the rule reads: its id, number and text.
Read = tuple[uuid.UUID, int, str]


def _rule_clause(conversation_id: int) -> ColumnElement[bool]:
    return and_(
        PassageLink.conversation_id == conversation_id,
        PassageLink.origin == ORIGIN_RULE,
        PassageLink.origin_detail == RULE_ISSUE_KEY,
        PassageLink.link_type == LINK_DISCUSSED,
    )


async def link_issue_keys(
    session: AsyncSession, conversation: Conversation, passage_ids: Sequence[uuid.UUID] | None = None
) -> tuple[int, int]:
    """Make the rule links (of *passage_ids* only, when given) match the text; ``(added, removed)``.

    Reads the passages in batches of :data:`_SCAN_BATCH`, so a long transcript
    is never held in memory at once.
    """
    added = removed = 0
    last = uuid.UUID(int=0)
    while True:
        stmt = select(Passage.id, Passage.number, Passage.text).where(
            Passage.kind == conversation.kind, Passage.conversation_id == conversation.id, Passage.id > last
        )
        if passage_ids is not None:
            stmt = stmt.where(Passage.id.in_(sorted(set(passage_ids))))
        batch: list[Read] = [
            (pid, number, text)
            for pid, number, text in await session.execute(stmt.order_by(Passage.id).limit(_SCAN_BATCH))
        ]
        if not batch:
            return added, removed
        more_added, more_removed = await _sync(session, conversation, batch)
        added, removed, last = added + more_added, removed + more_removed, batch[-1][0]


async def _sync(session: AsyncSession, conversation: Conversation, batch: list[Read]) -> tuple[int, int]:
    """The rule for one batch of ``(passage id, number, text)``."""
    found = {passage_id: keys for passage_id, _number, text in batch if (keys := keys_in(text))}
    numbers = {passage_id: number for passage_id, number, _text in batch}
    ids = await _own_project_issues(
        session,
        conversation.project_id,
        await resolve_issue_keys(session, {key for keys in found.values() for key in keys}),
    )
    wanted = {(pid, ids[key]) for pid, keys in found.items() for key in keys if key in ids}
    existing = {
        (passage_id, issue_id)
        for passage_id, issue_id in await session.execute(
            select(PassageLink.passage_id, PassageLink.target_issue_id).where(
                _rule_clause(conversation.id), PassageLink.passage_id.in_(list(numbers))
            )
        )
    }
    removed = await _remove_stale(session, conversation, existing - wanted)
    added = await _add(session, conversation, sorted(wanted - existing), numbers)
    return added, removed


async def issue_ids_in(session: AsyncSession, project_id: int | None, text: str) -> set[int]:
    """The issues of *project_id* (the conversation's) whose keys *text* says (the rule's reading of one text)."""
    if project_id is None:
        return set()
    return set(
        (await _own_project_issues(session, project_id, await resolve_issue_keys(session, keys_in(text)))).values()
    )


async def _own_project_issues(session: AsyncSession, project_id: int, ids: dict[str, int]) -> dict[str, int]:
    """Of the resolved keys, those of issues in the meeting's own project."""
    if not ids:
        return {}
    own = set(
        (
            await session.execute(
                select(Issue.id).where(Issue.id.in_(set(ids.values())), Issue.project_id == project_id)
            )
        ).scalars()
    )
    return {key: issue_id for key, issue_id in ids.items() if issue_id in own}


async def _remove_stale(
    session: AsyncSession, conversation: Conversation, stale: set[tuple[uuid.UUID, int | None]]
) -> int:
    """Delete rule links whose key left the text; confirmed and rejected ones stay."""
    if not stale:
        return 0
    result = await session.execute(
        delete(PassageLink)
        .where(
            _rule_clause(conversation.id),
            PassageLink.confirmed_at.is_(None),
            PassageLink.rejected_at.is_(None),
            tuple_(PassageLink.passage_id, PassageLink.target_issue_id).in_(sorted(stale)),
        )
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def _add(
    session: AsyncSession,
    conversation: Conversation,
    pairs: list[tuple[uuid.UUID, int]],
    numbers: dict[uuid.UUID, int],
) -> int:
    """Insert the new rule links; one the passage already has to that issue (by hand, or rejected) is skipped."""
    if not pairs:
        return 0
    columns = stamp(None, ORIGIN_RULE, RULE_ISSUE_KEY).columns()
    rows = [
        {
            "conversation_id": conversation.id,
            "passage_id": passage_id,
            "passage_number": numbers[passage_id],
            "link_type": LINK_DISCUSSED,
            "target_issue_id": issue_id,
            **columns,
        }
        for passage_id, issue_id in pairs
    ]
    added = 0
    for begin in range(0, len(rows), _INSERT_BATCH):
        result = await session.execute(
            insert(PassageLink)
            .values(rows[begin : begin + _INSERT_BATCH])
            .on_conflict_do_nothing(
                index_elements=["passage_id", "link_type", "target_issue_id"],
                index_where=PassageLink.target_issue_id.is_not(None),
            )
            .returning(PassageLink.id)
        )
        added += len(result.all())
    return added


async def link_conversation(
    session: AsyncSession, conversation_id: int, passage_ids: Sequence[uuid.UUID] | None = None
) -> tuple[int, int] | None:
    """Run the rule for one conversation (its *passage_ids*, or all) under the owner's and its row locks.

    None when the conversation or its owner is gone. The owner's lock comes first, as for every writer,
    so the run queues with link writes, edits and deletes.
    """
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None:
        return None
    try:
        await policy_for(conversation.kind).lock_owner(session, conversation)
        conversation = await lock(session, conversation)
    except NotFoundError:
        return None
    return await link_issue_keys(session, conversation, passage_ids)
