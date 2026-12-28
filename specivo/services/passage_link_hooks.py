"""How passage links, decisions and action items follow transcript edits: the hooks transcript review calls.

Registered once, on import (:func:`install`), through the conversations
facade (``register_link_hooks``, ``register_excerpts_removed`` and friends,
``register_link_check``); core's adapters
(:mod:`specivo.services.conversation_ports`) import this module. Each runs in
the edit's transaction, under the owner's and the conversation's row locks.

Links, decision sources and action items point at **excerpts** (schema
``conv``), whose parts follow every edit themselves (split, merge, edit,
redact, delete, replace: ``conversations.services.excerpt_hooks``). What is
left here:

- **An excerpt goes** (all its passages deleted, or a replace import):
  :func:`excerpts_removed`, called before it is deleted, removes its links
  (the held ones to dead targets audited, ``passage_link_audit``), and
  clears it as the source of decisions (they keep their meeting) and of
  action items (they stay on the meeting).
- **delete** (:meth:`PassageLinkHooks.has_links`): refused while a part of an
  excerpt with a held link to a live target starts or ends on the passage
  (``passage_link_guards.passage_has_live_links``). What counts as "held"
  (:func:`held_clause`): a link that is not rejected and is not an
  unconfirmed link of the issue-key rule. Rule links follow the text (they
  are made again from it after every change), so they never block deleting a
  passage or replacing a transcript; a rule link someone confirmed does. A
  link of origin ``rule`` without the issue-key detail is not made again
  from the text, so it is held like any other. Decisions and action items
  never block: they are not tied to words.
- **replace import**: refused with 409 ``transcript_has_links`` while the
  conversation holds a held link to a live target
  (:func:`conversation_has_links`); with ``force`` the excerpts go and their
  links with them, after ``passage_link_guards.refuse_forced_clear``; the
  quotes copied into issues stay recorded, as ``unknown``. Every import (replace
  or append, also into an empty transcript, ``_after_import``) and every passage
  delete (a delete, the second passage of a merge, :meth:`PassageLinkHooks.on_delete`)
  turns the conversation's copies, or those naming the passage, ``unknown``;
  :meth:`PassageLinkHooks.on_clear` does it too, before the passages go.
- **The issue-key rule's links** each have their own excerpt of one whole
  passage. A split leaves it on the first part; :meth:`PassageLinkHooks.on_split`
  moves it to the second part when only that still says the key (also a
  confirmed or rejected one, so a rejection follows the words). After a
  merge, of two links of the same type and target on the merged passage one
  is kept (made on purpose or confirmed over a suggestion over a rejected
  one); only rule links are dropped that way.
- **after an import or a review change**: the issue-key rule runs again
  once the transaction commits (task ``link_passages``, one per conversation
  and commit): over the whole transcript after an import, over the changed
  passages after a review change. Nothing sweeps a run lost to a broker
  that was down: the next change runs the rule again. Each run carries who
  made the change (``passage_link_actor.RuleActor``) and the keys they wrote
  (``grants``: the keys of an imported passage, the keys an edit added to a
  passage's text): keys of other projects link only among those, on their
  rights (``passage_link_rules``). A split, merge, speaker change, redaction
  or its undo writes no words, so it grants nothing: a key someone else
  wrote never links on the rights of whoever touched the passage later.
  Runs of one commit are merged per conversation and actor.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

from sqlalchemy import and_, not_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.sql_ids import id_in
from specivo.models.decision import Decision
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.passage_link import RULE_ISSUE_KEY, PassageLink
from specivo.models.provenance import ORIGIN_LLM, ORIGIN_RULE, ORIGIN_SIMILARITY
from specivo.models.user import User
from specivo.services.passage_link_actor import RuleActor, capture

logger = logging.getLogger(__name__)

#: Origins of links nobody made on purpose: they can be confirmed or rejected.
PENDING_ORIGINS = frozenset({ORIGIN_RULE, ORIGIN_LLM, ORIGIN_SIMILARITY})


def held_clause() -> ColumnElement[bool]:
    """Links that block a delete or a replace: not rejected, and not an unconfirmed issue-key rule link.

    True or false for every link, never NULL: ``origin`` is not nullable and
    :func:`_is_rule` is NULL-safe.
    """
    return and_(PassageLink.rejected_at.is_(None), not_(and_(_is_rule(), PassageLink.confirmed_at.is_(None))))


async def conversation_has_links(session: AsyncSession, conversation_id: int) -> bool:
    """Whether a passage of the conversation holds a link to a live target (a replace without ``force`` is refused)."""
    # Imported when first needed: passage_link_guards imports this module.
    from specivo.services.passage_link_guards import conversation_has_live_links

    return await conversation_has_live_links(session, conversation_id)


class PassageLinkHooks:
    """The link side of transcript review; see the module docstring.

    The hooks protocol passes what some hooks need and these do not (``ARG002``).
    """

    async def has_links(self, session: AsyncSession, passage_id: uuid.UUID) -> bool:
        # Imported when first needed: passage_link_guards imports this module.
        from specivo.services.passage_link_guards import passage_has_live_links

        return await passage_has_live_links(session, passage_id)

    async def on_split(
        self,
        session: AsyncSession,
        passage_id: uuid.UUID,
        new_passage_id: uuid.UUID,
        cut: int,  # noqa: ARG002
        second_offset: int,  # noqa: ARG002
    ) -> None:
        """A rule link (also a confirmed or rejected one) goes to the part that still says its key."""
        from specivo.services.passage_link_rules import issue_ids_in

        links = await _rule_links_on(session, passage_id)
        if not links:
            return
        refs = await conversations.passages_by_ids(session, (passage_id, new_passage_id))
        first, second = refs[passage_id], refs[new_passage_id]
        in_first = await issue_ids_in(session, first.project_id, first.text)
        in_second = await issue_ids_in(session, second.project_id, second.text)
        for link in links:
            if link.target_issue_id in in_second and link.target_issue_id not in in_first:
                await conversations.move_excerpt_to_passage(session, link.excerpt_id, second.id, second.number)

    async def on_merge(
        self,
        session: AsyncSession,
        first_id: uuid.UUID,
        second_id: uuid.UUID,  # noqa: ARG002
        shift: int,  # noqa: ARG002
    ) -> None:
        """Of links with the same type and target on the merged passage, rule links give way (module docstring)."""
        ids = sorted(await conversations.excerpts_ending_on(session, [first_id]))
        if not ids:
            return
        rows = list(
            (
                await session.execute(
                    select(PassageLink)
                    .where(PassageLink.excerpt_id.in_(ids))
                    .order_by(PassageLink.id)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        dropped = _rule_duplicates(rows)
        for row in dropped:
            await session.delete(row)
        if dropped:
            await session.flush()
            from specivo.services.excerpt_service import drop_unreferenced_rule_excerpts

            await drop_unreferenced_rule_excerpts(session, {row.excerpt_id for row in dropped})

    async def on_redact(self, session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:  # noqa: ARG002
        return None

    async def on_edit(self, session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:  # noqa: ARG002
        return None

    async def on_delete(self, session: AsyncSession, passage_ids: Sequence[uuid.UUID], actor: User) -> None:  # noqa: ARG002
        """Passages go (a delete, the second passage of a merge): the copies naming them become ``unknown``."""
        from specivo.services import meeting_proposal_redaction, quote_copies

        passages = await conversations.passages_by_ids(session, passage_ids)
        await quote_copies.forget_numbers_of(session, passages.values())
        await meeting_proposal_redaction.forget_numbers_of(session, passages.values())

    async def on_clear(self, session: AsyncSession, conversation_id: int, actor: User) -> None:  # noqa: ARG002
        """A replace import: the copies of the old transcript's words may now hold any passage (``unknown``)."""
        from specivo.services import meeting_proposal_redaction, quote_copies

        await quote_copies.forget_numbers(session, conversation_id)
        await meeting_proposal_redaction.forget_numbers(session, conversation_id)


async def _rule_links_on(session: AsyncSession, passage_id: uuid.UUID) -> list[PassageLink]:
    """The issue-key rule's links (any state) whose excerpt starts or ends a part on the passage."""
    ids = sorted(await conversations.excerpts_ending_on(session, [passage_id]))
    if not ids:
        return []
    return list(
        (
            await session.execute(
                select(PassageLink)
                .where(PassageLink.excerpt_id.in_(ids), _is_rule())
                .order_by(PassageLink.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )


async def excerpts_removed(session: AsyncSession, ids: Sequence[int], actor: User | None, trigger: str) -> None:
    """Excerpts *ids* go with their passages; see the module docstring.

    *trigger*: ``delete``, ``replace``, or ``retention`` (with no actor).
    """
    from specivo.services import passage_link_audit

    wanted = list(ids)
    dropped = await passage_link_audit.delete_links(session, id_in(PassageLink.excerpt_id, wanted))
    await passage_link_audit.audit_dropped(session, actor, dropped, trigger)
    await session.execute(
        update(Decision)
        .where(id_in(Decision.source_excerpt_id, wanted))
        .values(source_excerpt_id=None)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(MeetingActionItem)
        .where(id_in(MeetingActionItem.excerpt_id, wanted))
        .values(excerpt_id=None)
        .execution_options(synchronize_session=False)
    )


def _is_rule() -> ColumnElement[bool]:
    """Links of the issue-key rule, as :func:`_is_rule_link`; never NULL (``origin_detail`` is nullable).

    A plain ``=`` would make it NULL for a rule link without a detail, and
    :func:`held_clause` with it: the link would be neither held nor not held.
    Such a link is not the issue-key rule's, so nothing makes it again from
    the text: it is held unless rejected, like a link made on purpose.
    """
    return and_(PassageLink.origin == ORIGIN_RULE, PassageLink.origin_detail.is_not_distinct_from(RULE_ISSUE_KEY))


def _rank(link: PassageLink) -> int:
    """Which of two links to keep: one made on purpose or confirmed, then a suggestion, then a rejected one."""
    if link.rejected_at is not None:
        return 0
    if link.origin in PENDING_ORIGINS and link.confirmed_at is None:
        return 1
    return 2


def _key(link: PassageLink) -> tuple[str, int | None, int | None]:
    return (link.link_type, link.target_issue_id, link.target_wiki_page_id)


def _rule_duplicates(rows: list[PassageLink]) -> list[PassageLink]:
    """The rule links of *rows* that repeat another of the same type and target, all but the best kept."""
    groups: dict[tuple[str, int | None, int | None], list[PassageLink]] = {}
    for row in rows:
        groups.setdefault(_key(row), []).append(row)
    dropped: list[PassageLink] = []
    for group in groups.values():
        if len(group) < 2 or not any(_is_rule_link(row) for row in group):
            continue
        keep = max(group, key=lambda row: (_rank(row), -row.id))
        dropped += [row for row in group if row is not keep and _is_rule_link(row)]
    return dropped


def _is_rule_link(link: PassageLink) -> bool:
    return link.origin == ORIGIN_RULE and link.origin_detail == RULE_ISSUE_KEY


# ---------------------------------------------------------------------------
# The issue-key rule after a change
# ---------------------------------------------------------------------------

_PENDING_KEY = "specivo:passage_link_rules"
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="passage-links")


#: The keys an actor wrote, by passage: ``((passage id, (key, ...)), ...)``, sorted.
Grants = tuple[tuple[uuid.UUID, tuple[str, ...]], ...]


class RuleRun(NamedTuple):
    """A queued rule run: the conversation, its changed passages (None: all, after an import), who changed them.

    ``actor`` None: nobody in particular (the run links keys of the own project only). ``grants``: the
    keys the actor wrote, the only keys of other projects the run may link on the actor's rights.
    """

    conversation_id: int
    passage_ids: tuple[uuid.UUID, ...] | None
    actor: RuleActor | None = None
    grants: Grants = ()


def _merged(runs: list[RuleRun]) -> list[RuleRun]:
    """One run per conversation and actor: all its passages when any run asks for all, else their union.

    The grants are joined too.
    """
    merged: dict[tuple[int, RuleActor | None], set[uuid.UUID] | None] = {}
    grants: dict[tuple[int, RuleActor | None], dict[uuid.UUID, set[str]]] = {}
    for run in runs:
        key = (run.conversation_id, run.actor)
        if run.passage_ids is None or (key in merged and merged[key] is None):
            merged[key] = None
        else:
            merged.setdefault(key, set()).update(run.passage_ids)  # type: ignore[union-attr]
        joined = grants.setdefault(key, {})
        for passage_id, keys in run.grants:
            joined.setdefault(passage_id, set()).update(keys)
    return [
        RuleRun(cid, tuple(sorted(ids)) if ids is not None else None, actor, _grants_of(grants[(cid, actor)]))
        for (cid, actor), ids in sorted(merged.items(), key=lambda item: (item[0][0], _actor_order(item[0][1])))
    ]


def _grants_of(by_passage: dict[uuid.UUID, set[str]]) -> Grants:
    return tuple((passage_id, tuple(sorted(keys))) for passage_id, keys in sorted(by_passage.items()) if keys)


def grants_json(grants: Grants) -> list[list[object]]:
    """*grants* as a task argument."""
    return [[str(passage_id), list(keys)] for passage_id, keys in grants]


def grants_from_json(value: object) -> Grants:
    """The grants of a task argument; a malformed entry is left out (it grants nothing)."""
    out: dict[uuid.UUID, set[str]] = {}
    for entry in value if isinstance(value, list) else []:
        if not (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], list)):
            continue
        try:
            passage_id = uuid.UUID(str(entry[0]))
        except ValueError:
            continue
        out.setdefault(passage_id, set()).update(key for key in entry[1] if isinstance(key, str))
    return _grants_of(out)


def _actor_order(actor: RuleActor | None) -> tuple[int, int, int, int]:
    if actor is None:
        return (0, 0, 0, 0)
    return (1, actor.user_id, actor.person_id or 0, actor.api_key_id or 0)


def _task_args(run: RuleRun) -> list[object]:
    """The arguments of ``link_passages`` for *run* (a run without an actor keeps the older, shorter form)."""
    passage_ids = None if run.passage_ids is None else [str(pid) for pid in run.passage_ids]
    if run.actor is not None:
        return [run.conversation_id, passage_ids, run.actor.to_json(), grants_json(run.grants)]
    return [run.conversation_id] if passage_ids is None else [run.conversation_id, passage_ids]


def queue_rule_runs(runs: list[RuleRun]) -> int:
    """Queue ``link_passages`` once per conversation and actor; how many went.

    Never raises (a later change queues it again).
    """
    from specivo.tasks.meetings import link_passages

    queued = 0
    for run in _merged(runs):
        conversation_id = run.conversation_id
        args = _task_args(run)
        try:
            link_passages.apply_async(args=args, retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail anything
            logger.warning(
                "Could not queue the passage link rule of conversation %d (%s)", conversation_id, type(exc).__name__
            )
            continue
        queued += 1
    return queued


def _queue_committed(runs: list[RuleRun]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(queue_rule_runs, runs)


_pending: AfterCommitQueue[RuleRun] = AfterCommitQueue(_PENDING_KEY, _queue_committed)


def pending_rule_runs(session: AsyncSession) -> list[RuleRun]:
    """The rule runs the session's transaction queues when it commits (tests)."""
    return _pending.pending(session)


async def _after_change(
    session: AsyncSession,
    conversation_id: int,
    changed: Sequence[uuid.UUID],
    _removed: Sequence[uuid.UUID],
    actor: User,
    written: conversations.Written = (),
) -> None:
    if changed:
        _pending.append(session, RuleRun(conversation_id, tuple(changed), capture(actor), _granted(written)))


async def _after_import(
    session: AsyncSession, conversation_id: int, actor: User, written: conversations.Written
) -> None:
    from specivo.services import meeting_proposal_redaction, quote_copies

    # Any import (replace or append) may bring words under numbers a copy named, or other numbers.
    await quote_copies.forget_numbers(session, conversation_id)
    await meeting_proposal_redaction.forget_numbers(session, conversation_id)
    _pending.append(session, RuleRun(conversation_id, None, capture(actor), _granted(written)))


def _granted(written: conversations.Written) -> Grants:
    """The keys *written* adds to each passage's text (``passage_link_rules.introduced_keys``)."""
    from specivo.services.passage_link_rules import introduced_keys

    return introduced_keys(written)


async def _refuse_forced_clear(session: AsyncSession, conversation_id: int, actor: User) -> None:
    """``passage_link_guards.refuse_forced_clear``, imported when first needed (it imports this module)."""
    from specivo.services.passage_link_guards import refuse_forced_clear

    await refuse_forced_clear(session, conversation_id, actor)


_hooks = PassageLinkHooks()


def install() -> None:
    """Register the hooks (idempotent); called on import."""
    conversations.register_link_hooks(_hooks)
    conversations.register_reindex(_after_change)
    conversations.register_imported(_after_import)
    conversations.register_link_check(conversation_has_links)
    conversations.register_forced_clear_check(_refuse_forced_clear)
    conversations.register_excerpts_removed(excerpts_removed)


install()
