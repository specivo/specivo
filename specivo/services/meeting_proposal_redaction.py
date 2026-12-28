"""Meeting proposals and transcript redaction: a proposal citing what a redaction hid stops carrying its words.

A proposal's ``quote`` is a literal excerpt of its cited passages, and its
text fields (a summary, a decision's title, statement and rationale, an
action item's text) may repeat what was said. So:

- **at the redaction** (``quote_copies.redact``, the one path REST, the web
  pages and MCP take), in the same transaction, every proposal of the
  meeting whose cited passages meet the *lineage* of the redacted passage
  (the number and every number a split or a merge joined to it,
  ``conversations.passage_lineage``), every summary proposal (a summary
  speaks for the whole meeting) and every proposal whose numbers are
  unknown, loses its quote and has its text fields replaced by the
  redaction placeholder, in ``payload`` and ``decided_payload`` alike
  (:func:`scrub`). Nothing of it is kept, so a later purge of the redaction
  leaves no copy behind here either; undoing the redaction does not bring
  the text back;
- **at every read** (:func:`masked_ids`), whatever path made the redaction,
  a proposal citing a passage in the lineage of any current redaction (or
  one whose numbers are unknown, in a meeting with any redaction) is shown
  with no quote and placeholder text (``redacted: true``);
- **numbers that no longer name the words**: any import into the transcript
  marks every proposal of the meeting ``numbers_unknown``
  (:func:`forget_numbers`), and the delete of a passage (a delete, the
  second passage of a merge) marks those citing it (:func:`forget_numbers_of`),
  as ``quote_copies`` does with its copies.

The rule follows the cited numbers (and every summary): a decision or an
action item that cites other passages but repeats the hidden words in its
own text is not found, as a typed action item is not. Proposals citing a
redacted passage are dropped at propose (``passage_redacted``), and a masked
or renumbered proposal cannot be accepted (``meeting_proposal_accept``).

What an accepted proposal made: a decision and an action item's issue are
already listed by the redaction's quote copies (``quote_copies.record_decision``,
``record_unknown``). The meeting's summary and the action items made from
proposals hit by the redaction are named in the redaction's answer
(:class:`Scrubbed`); a summary still equal to the accepted text is replaced by
the placeholder.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select, update

from specivo.conversations import api as conversations
from specivo.models.meeting import Meeting
from specivo.models.meeting_proposal import KIND_SUMMARY, STATUS_ACCEPTED, MeetingProposal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: The payload fields that hold free text (what was said may be in them).
TEXT_FIELDS: frozenset[str] = frozenset({"text", "title", "statement", "rationale"})


@dataclass
class Scrubbed:
    """What a redaction did to the meeting's proposals, for its answer."""

    #: Proposals whose quote and text were cleared.
    cleared: int = 0
    #: What accepting those proposals made that may still hold the words: ``summary``, ``action_item:<id>``.
    results: list[str] = field(default_factory=list)
    #: The meeting's summary was the accepted text and now reads as the placeholder.
    summary_masked: bool = False


def masked_payload(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """*payload* with every text field replaced by the redaction placeholder; None stays None."""
    if payload is None:
        return None
    return {
        name: conversations.REDACTED_PLACEHOLDER if name in TEXT_FIELDS and value else value
        for name, value in payload.items()
    }


def _cites(proposal: MeetingProposal, numbers: set[int]) -> bool:
    """Whether a current redaction of *numbers* masks *proposal* at a read (unknown numbers count too).

    Summaries are not masked by kind here: every summary proposal made before a redaction was scrubbed by it,
    and one made after it must stay acceptable.
    """
    return proposal.numbers_unknown or bool(numbers.intersection(proposal.passage_numbers))


def _accepted_text(proposal: MeetingProposal) -> str | None:
    payload = proposal.decided_payload if proposal.decided_payload is not None else proposal.payload
    text = payload.get("text")
    return str(text) if text else None


def _note_result(out: Scrubbed, meeting: Meeting, proposal: MeetingProposal, *, keep_summary: bool) -> None:
    """Name what accepting *proposal* made; mask the summary while it is still the accepted text."""
    if proposal.status != STATUS_ACCEPTED:
        return
    if proposal.kind == KIND_SUMMARY:
        if not keep_summary and meeting.summary is not None and meeting.summary == _accepted_text(proposal):
            meeting.summary = conversations.REDACTED_PLACEHOLDER
            out.summary_masked = True
        if "summary" not in out.results:
            out.results.append("summary")
    elif proposal.result_action_item_id is not None:
        out.results.append(f"action_item:{proposal.result_action_item_id}")


async def scrub(
    session: AsyncSession, meeting: Meeting, redacted: Iterable[int], *, keep_summary: bool = False
) -> Scrubbed:
    """Clear the quote and text of *meeting*'s proposals citing the lineage of *redacted* (or unknown numbers).

    *keep_summary*: the meeting's own summary stays although it is the accepted text of a proposal.
    """
    conversation = await conversations.get(session, meeting.conversation_id)
    lineage = await conversations.passage_lineage(session, conversation, list(redacted))
    out = Scrubbed()
    if not lineage:
        return out
    rows = (
        await session.execute(
            select(MeetingProposal)
            .where(
                MeetingProposal.meeting_id == meeting.id,
                or_(
                    MeetingProposal.passage_numbers.overlap(sorted(lineage)),
                    MeetingProposal.numbers_unknown,
                    MeetingProposal.kind == KIND_SUMMARY,
                ),
            )
            .order_by(MeetingProposal.id)
            .with_for_update()
        )
    ).scalars()
    for proposal in rows:
        _note_result(out, meeting, proposal, keep_summary=keep_summary)
        proposal.quote = None
        proposal.payload = masked_payload(proposal.payload) or {}
        proposal.decided_payload = masked_payload(proposal.decided_payload)
        out.cleared += 1
    if out.cleared:
        await session.flush()
    return out


async def redacted_lineage(session: AsyncSession, conversation_id: int) -> set[int]:
    """The numbers of the conversation's current redactions and every number a split or a merge joined to them."""
    conversation = await conversations.get(session, conversation_id)
    redacted = await conversations.redacted_numbers(session, conversation)
    if not redacted:
        return set()
    return await conversations.passage_lineage(session, conversation, redacted)


async def masked_ids(session: AsyncSession, conversation_id: int, proposals: Sequence[MeetingProposal]) -> set[int]:
    """The ids of *proposals* (of one meeting) citing a passage in the lineage of a current redaction.

    With any redaction in the meeting, a proposal whose numbers are unknown counts too.
    """
    if not proposals:
        return set()
    lineage = await redacted_lineage(session, conversation_id)
    if not lineage:
        return set()
    return {p.id for p in proposals if _cites(p, lineage)}


def _of_conversation(conversation_id: int) -> Any:
    return MeetingProposal.meeting_id.in_(select(Meeting.id).where(Meeting.conversation_id == conversation_id))


async def forget_numbers(session: AsyncSession, conversation_id: int) -> None:
    """An import into the transcript: every proposal of its meeting may cite other words now."""
    await session.execute(
        update(MeetingProposal)
        .where(_of_conversation(conversation_id), MeetingProposal.numbers_unknown.is_(False))
        .values(numbers_unknown=True)
        .execution_options(synchronize_session=False)
    )


async def forget_numbers_of(session: AsyncSession, passages: Iterable[conversations.PassageRef]) -> None:
    """Passages are about to be deleted: the proposals citing them may cite other words, or none."""
    by_conversation: dict[int, set[int]] = {}
    for passage in passages:
        by_conversation.setdefault(passage.conversation_id, set()).add(passage.number)
    for conversation_id, numbers in sorted(by_conversation.items()):
        await session.execute(
            update(MeetingProposal)
            .where(_of_conversation(conversation_id), MeetingProposal.passage_numbers.overlap(sorted(numbers)))
            .values(numbers_unknown=True)
            .execution_options(synchronize_session=False)
        )
