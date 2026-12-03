"""The issue-key rule of passage links: an issue key said in a meeting links the passage to that issue.

:func:`link_issue_keys` makes the rule links of a meeting (origin ``rule``,
detail ``issue_key``, type ``discussed``) equal what its passage texts say now:

- **What is a key.** The pattern of the Markdown autolinker
  (``markdown_service.find_issue_ref_candidates``): an upper-case project
  key, a hyphen and a number, standing as a word: "ACME-17." and
  "(ACME-17)" match, "XACME-17" is the key ``XACME-17`` (another project),
  and lower-case "acme-17" is not a key, exactly as in an issue's text. At
  most :data:`MAX_KEYS_PER_PASSAGE` distinct keys of one passage are read.
- **What it resolves to.** The issue the key names now, a ref it had before
  a move, or its number under a project's old key
  (``entity_link_store.resolve_issue_keys``, as for text links). A key of
  no issue makes nothing. Who may see the issue is decided when a link is
  read, as for text links: a meeting reader sees a link only to an issue
  they may see, and a reader of the issue sees the quote only when they may
  open the meeting.
- **Rejected stays rejected.** A rejected rule link keeps its row
  (``rejected_at``), and the unique index (passage, type, target) keeps the
  rule from making it again. A link someone made by hand to the same issue
  blocks it the same way.
- **Follows the text.** A rule link whose key is no longer in the passage
  goes, unless someone confirmed or rejected it.

Idempotent: a second run changes nothing. The rule runs as the task
``link_passages`` after an import and after every review change, under the
meeting's row lock, so it never interleaves with an edit; it runs
autonomously (no person asked for it).
"""

from __future__ import annotations

from sqlalchemy import and_, delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.meeting import Meeting
from specivo.models.passage import Passage
from specivo.models.passage_link import LINK_DISCUSSED, RULE_ISSUE_KEY, PassageLink
from specivo.models.provenance import ORIGIN_RULE
from specivo.services.entity_link_store import resolve_issue_keys
from specivo.services.markdown_service import find_issue_ref_candidates
from specivo.services.provenance import stamp

#: Distinct keys read from one passage; the rest of a passage listing hundreds of keys is not linked.
MAX_KEYS_PER_PASSAGE = 50
_INSERT_BATCH = 500


def keys_in(text: str) -> list[str]:
    """The distinct issue keys of *text* the rule reads, sorted, at most :data:`MAX_KEYS_PER_PASSAGE`."""
    return sorted(find_issue_ref_candidates(text))[:MAX_KEYS_PER_PASSAGE]


def _rule_clause(meeting_id: int) -> ColumnElement[bool]:
    return and_(
        PassageLink.meeting_id == meeting_id,
        PassageLink.origin == ORIGIN_RULE,
        PassageLink.origin_detail == RULE_ISSUE_KEY,
        PassageLink.link_type == LINK_DISCUSSED,
    )


async def link_issue_keys(session: AsyncSession, meeting: Meeting) -> tuple[int, int]:
    """Make the meeting's rule links match its passages; ``(added, removed)``. See the module docstring."""
    found: dict[int, list[str]] = {}
    for passage_id, text in await session.execute(
        select(Passage.id, Passage.text).where(Passage.meeting_id == meeting.id)
    ):
        keys = keys_in(text)
        if keys:
            found[passage_id] = keys
    ids = await resolve_issue_keys(session, {key for keys in found.values() for key in keys})
    wanted = {(pid, ids[key]) for pid, keys in found.items() for key in keys if key in ids}
    existing = {
        (passage_id, issue_id)
        for passage_id, issue_id in await session.execute(
            select(PassageLink.passage_id, PassageLink.target_issue_id).where(_rule_clause(meeting.id))
        )
    }
    removed = await _remove_stale(session, meeting, existing - wanted)
    added = await _add(session, meeting, sorted(wanted - existing))
    return added, removed


async def _remove_stale(session: AsyncSession, meeting: Meeting, stale: set[tuple[int, int | None]]) -> int:
    """Delete rule links whose key left the text; confirmed and rejected ones stay."""
    if not stale:
        return 0
    result = await session.execute(
        delete(PassageLink)
        .where(
            _rule_clause(meeting.id),
            PassageLink.confirmed_at.is_(None),
            PassageLink.rejected_at.is_(None),
            tuple_(PassageLink.passage_id, PassageLink.target_issue_id).in_(sorted(stale)),
        )
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def _add(session: AsyncSession, meeting: Meeting, pairs: list[tuple[int, int]]) -> int:
    """Insert the new rule links; one the passage already has to that issue (by hand, or rejected) is skipped."""
    if not pairs:
        return 0
    columns = stamp(None, ORIGIN_RULE, RULE_ISSUE_KEY).columns()
    rows = [
        {
            "meeting_id": meeting.id,
            "passage_id": passage_id,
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


async def link_meeting(session: AsyncSession, meeting_id: int) -> tuple[int, int] | None:
    """Run the rule for one meeting under its row lock; None when the meeting is gone."""
    meeting = await session.scalar(select(Meeting).where(Meeting.id == meeting_id).with_for_update())
    if meeting is None:
        return None
    return await link_issue_keys(session, meeting)
