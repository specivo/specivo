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
  (``entity_link_store.resolve_issue_keys``, as for text links). A key of
  no issue makes nothing.
- **Whose rights.** An issue of the meeting's own project links for nobody
  in particular. An issue of **another project** links only on the rights
  of whoever made the change that queued the run (``passage_link_actor``),
  and only when they wrote that key: in a passage they imported, or added
  by their edit of its text (``RuleRun.grants``; a split, merge, speaker
  change, redaction or undo writes nothing, so it links no such key, and a
  key someone else wrote never links on a later editor's rights):
  they, and for an agent the person it acts for, must see the issue and hold
  ``edit_issues`` on it, as for linking it by hand
  (``meeting_link_service.linkable_issues``), within their key's project
  limit. A quote on an issue shows the meeting's words inline, so whoever
  may write a transcript must not put words on issues they could not link
  themselves. A key that fails the check makes no link and leaves no trace:
  nothing is audited or logged about it. A run with no actor (a job queued
  before the actor was carried, a system import) links the own project only.
  Such a link records its maker (``created_by_id``, the key and the person
  acted for), and the run writes a security audit row naming the links it
  made (one per batch of passages it reads) (``passage_link_audit.audit_rule_links_added``); own-project links stay
  the rule's own (the task's principal, autonomous).
  Who may see the issue is decided when a link is read: a meeting reader
  sees a link only to an issue they may see, and a reader of the issue sees
  the quote only when they may open the meeting.
- **One excerpt each.** A rule link quotes its own excerpt of the whole
  passage (origin ``rule``, so a split or merge keeps it on one passage,
  ``passage_link_hooks``); a rule link that goes takes its excerpt with it
  when nothing else points there.
- **Rejected stays rejected.** A rejected rule link keeps its row
  (``rejected_at``), and the rule does not make a link of a passage that
  already has one to that issue. A ``discussed`` link someone made by hand
  to the same issue, on an excerpt starting on the passage, blocks it the
  same way.
- **Follows the text.** A rule link whose key is no longer in the passage
  goes, unless someone confirmed or rejected it. A link made on someone's
  rights whose key is still there stays, whoever runs the rule next and
  wherever the issue is now: it was allowed when it was made, and only new
  links are judged on the current actor's rights. A link made for nobody (an
  own-project key) goes once its issue is in another project: nobody's
  rights were judged for it there.
- **The meeting side too.** Keys of other projects link only while the actor
  (and an agent's person) may still open the meeting and holds
  ``manage_meetings`` in its project, as linking by hand needs.

The same run matches the glossary's terms in the same passages
(``glossary_passages``).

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
from dataclasses import dataclass
from typing import cast

from sqlalchemy import and_, delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.conversations.api import Conversation
from specivo.core.exceptions import NotFoundError
from specivo.models.issue import Issue
from specivo.models.passage_link import LINK_DISCUSSED, RULE_ISSUE_KEY, PassageLink
from specivo.models.provenance import ORIGIN_RULE
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.entity_link_store import resolve_issue_keys
from specivo.services.excerpt_service import drop_unreferenced_rule_excerpts
from specivo.services.markdown_service import find_issue_ref_candidates
from specivo.services.passage_link_actor import BoundActor, RuleActor, resolve
from specivo.services.permission_service import Permission, check_module_permission
from specivo.services.provenance import Stamp, stamp

#: Distinct keys read from one passage; the rest of a passage listing hundreds of keys is not linked.
MAX_KEYS_PER_PASSAGE = 50
_INSERT_BATCH = 500
#: Passages read per query.
_SCAN_BATCH = 500


def keys_in(text: str) -> list[str]:
    """The distinct issue keys of *text* the rule reads, sorted, at most :data:`MAX_KEYS_PER_PASSAGE`."""
    return sorted(find_issue_ref_candidates(text))[:MAX_KEYS_PER_PASSAGE]


#: Keys an actor wrote, at most this many per run: the rest may link only if they name the own project.
MAX_GRANTED_KEYS = 2000


def introduced_keys(written: Sequence[tuple[uuid.UUID, str, str]]) -> tuple[tuple[uuid.UUID, tuple[str, ...]], ...]:
    """The keys each ``(passage id, old text, new text)`` of *written* adds, by passage (a run's grants).

    At most :data:`MAX_GRANTED_KEYS` in all; passages that add none are left out.
    """
    out: list[tuple[uuid.UUID, tuple[str, ...]]] = []
    room = MAX_GRANTED_KEYS
    for passage_id, old_text, new_text in written:
        # Every key of the old text counts as there before, not only the ones the cap reads: a key
        # the old text held past the cap was written by someone else, also when it moves into the window.
        added = sorted(set(keys_in(new_text)) - find_issue_ref_candidates(old_text))[:room]
        if added:
            out.append((passage_id, tuple(added)))
            room -= len(added)
        if room <= 0:
            break
    return tuple(sorted(out))


#: One passage the rule reads: its id, number and text.
Read = tuple[uuid.UUID, int, str]


def _rule_clause(conversation_id: int) -> ColumnElement[bool]:
    return and_(
        PassageLink.conversation_id == conversation_id,
        PassageLink.origin == ORIGIN_RULE,
        PassageLink.origin_detail == RULE_ISSUE_KEY,
        PassageLink.link_type == LINK_DISCUSSED,
    )


@dataclass(frozen=True, slots=True)
class _Existing:
    """What the passages of one batch hold: the rule's links, and every discussed link, by (passage, issue).

    ``unowned``: the ids of the rule's links made for nobody (no ``created_by_id``).
    """

    rule: dict[tuple[uuid.UUID, int], list[int]]
    taken: set[tuple[uuid.UUID, int]]
    unowned: set[int]


async def _existing(session: AsyncSession, conversation_id: int, passage_ids: list[uuid.UUID]) -> _Existing:
    """The discussed issue links whose excerpts start on one of *passage_ids* (rule links apart, by link id)."""
    excerpt_ids = sorted(await conversations.excerpts_ending_on(session, passage_ids))
    rule: dict[tuple[uuid.UUID, int], list[int]] = {}
    taken: set[tuple[uuid.UUID, int]] = set()
    unowned: set[int] = set()
    if not excerpt_ids:
        return _Existing(rule, taken, unowned)
    rows = (
        await session.execute(
            select(
                PassageLink.id,
                PassageLink.excerpt_id,
                PassageLink.target_issue_id,
                PassageLink.origin_detail,
                PassageLink.origin,
                PassageLink.created_by_id,
            ).where(
                PassageLink.conversation_id == conversation_id,
                PassageLink.excerpt_id.in_(excerpt_ids),
                PassageLink.link_type == LINK_DISCUSSED,
                PassageLink.target_issue_id.is_not(None),
            )
        )
    ).all()
    starts = {
        ref.id: ref.parts[0].passage_id
        for ref in (await conversations.excerpts_by_ids(session, {row.excerpt_id for row in rows})).values()
        if ref.parts
    }
    wanted = set(passage_ids)
    for row in rows:
        start = starts.get(row.excerpt_id)
        if start is None or start not in wanted:
            continue
        pair = (start, int(row.target_issue_id))
        taken.add(pair)
        if row.origin == ORIGIN_RULE and row.origin_detail == RULE_ISSUE_KEY:
            rule.setdefault(pair, []).append(int(row.id))
            if row.created_by_id is None:
                unowned.add(int(row.id))
    return _Existing(rule, taken, unowned)


async def link_issue_keys(
    session: AsyncSession,
    conversation: Conversation,
    passage_ids: Sequence[uuid.UUID] | None = None,
    actor: BoundActor | None = None,
    granted: frozenset[tuple[uuid.UUID, int]] = frozenset(),
) -> tuple[int, int]:
    """Make the rule links (of *passage_ids* only, when given) match the text; ``(added, removed)``.

    *actor*: whose rights keys of other projects link on (none: the own project only), and only
    those of *granted* (``(passage id, issue id)`` of the keys the actor wrote, :func:`granted_pairs`).
    Reads the passages in batches of :data:`_SCAN_BATCH`, so a long transcript
    is never held in memory at once.
    """
    added = removed = 0
    last = uuid.UUID(int=0)
    while True:
        batch: list[Read] = await conversations.scan_texts(
            session, conversation.id, conversation.kind, after=last, limit=_SCAN_BATCH, ids=passage_ids
        )
        if not batch:
            return added, removed
        more_added, more_removed = await _sync(session, conversation, batch, actor, granted)
        added, removed, last = added + more_added, removed + more_removed, batch[-1][0]


#: ``(passage id, issue id)`` of a key a passage says, with the issue's project id.
Said = dict[tuple[uuid.UUID, int], int]


async def _said(session: AsyncSession, batch: list[Read]) -> Said:
    """Every key the batch's texts say that names an issue, in any project (what rule links may stay on)."""
    found = {passage_id: keys for passage_id, _number, text in batch if (keys := keys_in(text))}
    ids = await resolve_issue_keys(session, {key for keys in found.values() for key in keys})
    projects = await _issue_projects(session, set(ids.values()))
    return {
        (pid, ids[key]): projects[ids[key]]
        for pid, keys in found.items()
        for key in keys
        if key in ids and ids[key] in projects
    }


async def granted_pairs(
    session: AsyncSession, grants: Sequence[tuple[uuid.UUID, Sequence[str]]]
) -> frozenset[tuple[uuid.UUID, int]]:
    """``(passage id, issue id)`` of the keys of *grants* that name an issue (as the rule resolves them)."""
    ids = await resolve_issue_keys(session, {key for _pid, keys in grants for key in keys})
    return frozenset((pid, ids[key]) for pid, keys in grants for key in keys if key in ids)


async def _sync(
    session: AsyncSession,
    conversation: Conversation,
    batch: list[Read],
    actor: BoundActor | None,
    granted: frozenset[tuple[uuid.UUID, int]],
) -> tuple[int, int]:
    """The rule for one batch of ``(passage id, number, text)``."""
    numbers = {passage_id: number for passage_id, number, _text in batch}
    said = await _said(session, batch)
    existing = await _existing(session, conversation.id, list(numbers))
    stale = _stale(existing, said, conversation.project_id)
    removed = await _remove_stale(session, conversation, stale)
    new = {pair: project_id for pair, project_id in said.items() if pair not in existing.taken}
    own = sorted(pair for pair, project_id in new.items() if project_id == conversation.project_id)
    added = len(await _add(session, conversation, own, numbers, stamp(None, ORIGIN_RULE, RULE_ISSUE_KEY)))
    other = {
        pair: project_id
        for pair, project_id in new.items()
        if project_id != conversation.project_id and pair in granted
    }
    added += await _add_other_projects(session, conversation, other, numbers, actor)
    return added, removed


def _stale(existing: _Existing, said: Said, project_id: int | None) -> list[int]:
    """The rule links to remove: their key left the text, or a link made for nobody whose issue left the project.

    A link made for nobody (an own-project key) was never judged on anyone's
    rights, so it goes once its issue moved to another project; a link made
    on someone's rights stays while its key is in the text.
    """
    return [
        link_id
        for pair, link_ids in existing.rule.items()
        for link_id in link_ids
        if pair not in said or (said[pair] != project_id and link_id in existing.unowned)
    ]


async def _add_other_projects(
    session: AsyncSession,
    conversation: Conversation,
    pairs: Said,
    numbers: dict[uuid.UUID, int],
    actor: BoundActor | None,
) -> int:
    """Link the keys of other projects that *actor* may link by hand, recorded as theirs and audited."""
    if actor is None or not pairs:
        return 0
    from specivo.services.meeting_link_service import linkable_issues
    from specivo.services.passage_link_audit import audit_rule_links_added

    projects = {issue_id: project_id for (_pid, issue_id), project_id in pairs.items()}
    with actor.bound() as user:
        if not await _still_manages(session, user, conversation):
            return 0
        allowed = await linkable_issues(session, user, projects)
        wanted = sorted(pair for pair in pairs if pair[1] in allowed)
        if not wanted:
            return 0
        made = await _add(session, conversation, wanted, numbers, stamp(user, ORIGIN_RULE, RULE_ISSUE_KEY))
        await audit_rule_links_added(
            session, user, conversation.id, [(link_id, issue_id, projects[issue_id]) for link_id, issue_id in made]
        )
    return len(made)


async def _still_manages(session: AsyncSession, user: User, conversation: Conversation) -> bool:
    """Whether *user* (and an agent's person) may still open the meeting and hold ``manage_meetings`` there.

    The meeting side of linking by hand, judged without raising or auditing,
    under the actor's principal (so an agent's person's sight binds it); the
    caller then links nothing of another project. False for a conversation
    that is no meeting (its row is locked by ``link_conversation``).
    """
    from specivo.models.meeting import Meeting
    from specivo.services.meeting_visibility import is_visible

    project_id = conversation.project_id
    meeting = await session.scalar(select(Meeting).where(Meeting.conversation_id == conversation.id))
    if project_id is None or meeting is None:
        return False
    if not await check_module_permission(session, user, project_id, Permission.MANAGE_MEETINGS):
        return False
    if await acting_principal.person_refusal(session, user, Permission.MANAGE_MEETINGS, project_id) is not None:
        return False
    return await is_visible(session, meeting, user)


async def issue_ids_in(session: AsyncSession, project_id: int | None, text: str) -> set[int]:
    """The issues whose keys *text* says, in any project (the rule's reading of one text; links follow it).

    None for a conversation of no project (*project_id* None): the rule makes no links there.
    """
    if project_id is None:
        return set()
    return set((await resolve_issue_keys(session, keys_in(text))).values())


async def _issue_projects(session: AsyncSession, issue_ids: set[int]) -> dict[int, int]:
    """The project id of each issue of *issue_ids* that exists."""
    if not issue_ids:
        return {}
    rows = await session.execute(select(Issue.id, Issue.project_id).where(Issue.id.in_(sorted(issue_ids))))
    return {int(issue_id): int(project_id) for issue_id, project_id in rows.all()}


async def _remove_stale(session: AsyncSession, conversation: Conversation, link_ids: list[int]) -> int:
    """Delete the rule links of *link_ids* whose key left the text; confirmed and rejected ones stay."""
    if not link_ids:
        return 0
    rows = (
        await session.execute(
            delete(PassageLink)
            .where(
                _rule_clause(conversation.id),
                PassageLink.confirmed_at.is_(None),
                PassageLink.rejected_at.is_(None),
                PassageLink.id.in_(sorted(link_ids)),
            )
            .returning(PassageLink.excerpt_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    await drop_unreferenced_rule_excerpts(session, {row.excerpt_id for row in rows})
    return len(rows)


async def _add(
    session: AsyncSession,
    conversation: Conversation,
    pairs: list[tuple[uuid.UUID, int]],
    numbers: dict[uuid.UUID, int],
    provenance: Stamp,
) -> list[tuple[int, int]]:
    """Insert the new rule links, each on a new excerpt of its whole passage; their ``(link id, issue id)``."""
    if not pairs:
        return []
    columns = provenance.columns()
    made: list[tuple[int, int]] = []
    for begin in range(0, len(pairs), _INSERT_BATCH):
        chunk = pairs[begin : begin + _INSERT_BATCH]
        excerpt_ids = await conversations.create_passage_excerpts(
            session, conversation.id, [(passage_id, numbers[passage_id]) for passage_id, _issue in chunk], columns
        )
        rows = [
            {
                "conversation_id": conversation.id,
                "excerpt_id": excerpt_id,
                "link_type": LINK_DISCUSSED,
                "target_issue_id": issue_id,
                **columns,
            }
            for excerpt_id, (_passage_id, issue_id) in zip(excerpt_ids, chunk, strict=True)
        ]
        result = await session.execute(
            insert(PassageLink).values(rows).returning(PassageLink.id, PassageLink.target_issue_id)
        )
        made += [(int(link_id), cast("int", issue_id)) for link_id, issue_id in result.all()]
    return made


async def link_conversation(
    session: AsyncSession,
    conversation_id: int,
    passage_ids: Sequence[uuid.UUID] | None = None,
    actor: RuleActor | None = None,
    grants: Sequence[tuple[uuid.UUID, Sequence[str]]] = (),
) -> tuple[int, int] | None:
    """Run the rule for one conversation (its *passage_ids*, or all) under the owner's and its row locks.

    *actor*: who made the change that queued the run, judged afresh under the
    locks (``passage_link_actor.resolve``); *grants*: the keys they wrote, by
    passage (``passage_link_hooks.RuleRun.grants``), the only keys of other
    projects the run may link. None when the conversation or its owner is
    gone, and for a chat, whose messages the rule does not link. The owner's
    lock comes first, as for every writer, so the run queues with link
    writes, edits and deletes.
    """
    try:
        conversation = await conversations.get(session, conversation_id)
        if conversation.kind != conversations.KIND_MEETING:
            return None  # links quote passages by their position in a transcript, which a chat message has not
        await conversations.policy_for(conversation.kind).lock_owner(session, conversation)
        conversation = await conversations.lock(session, conversation)
    except NotFoundError:
        return None
    bound = await resolve(session, actor) if grants else None
    granted = await granted_pairs(session, grants) if bound is not None else frozenset()
    result = await link_issue_keys(session, conversation, passage_ids, bound, granted)
    # Glossary terms said in the same passages (``glossary_passages``), under the same locks.
    from specivo.services.glossary_passages import match_conversation

    await match_conversation(session, conversation.id, passage_ids)
    return result
