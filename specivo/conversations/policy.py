"""What differs between kinds of conversation: one policy object per kind.

The passage services of this package (import, review, redaction, speakers,
history, links) work on a :class:`~specivo.conversations.models.conversation.Conversation`
and never on the record that owns it. Everything that depends on the kind of
conversation comes from its policy, looked up with :func:`policy_for`:

- **access**: the checks before a write, the owner's row lock and then the
  conversation's row lock, in that order (:meth:`ConversationPolicy.begin_write`,
  :meth:`ConversationPolicy.begin_import`); a hand speaker mapping asks its
  listeners first, which may lock what comes before the owner (a meeting's series);
- **limits**: the passage cap and whether review (an import, an edit, split,
  merge, delete, verify) is offered (:attr:`ConversationPolicy.reviewable`);
  redaction always is;
- **reading order**: by position, or by time (:attr:`ConversationPolicy.reads_by_time`);
- **time**: the ``occurred_at`` of a passage, which also gives its id and so
  its month partition;
- **audit and events**: the audit event of each change, and what is
  announced to readers afterwards;
- **the owner's transcript state**: status, verification and warning counts
  (:class:`TranscriptOwner`), which the meeting keeps on its own row;
- **people**: the roster that speaker matching tries first, adding a person to
  it, and pruning external people a restricted owner no longer names;
- **access**: who should open the conversation (:meth:`ConversationPolicy.expected_access`),
  which the nightly orphan sweep compares with ``conversation_members``.

Two exist: ``meeting`` (``specivo.services.meeting_conversation``, in core,
since it reads meetings) and ``chat`` (:mod:`specivo.conversations.chat_policy`,
here: a chat owns itself). A policy registers itself with
:func:`register_policy` when its module is imported; core's adapters
(``ports.CORE_ADAPTERS``), which :func:`policy_for` loads on first use, import
both, so a caller never depends on import order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import ports
from specivo.conversations.ports import PersonKey
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from fastapi import Request

    from specivo.conversations.models.conversation import Conversation
    from specivo.models.user import User

#: Generic names of the audit events a passage service writes; each policy maps them to its own event.
EVENT_TRANSCRIPT_IMPORTED = "transcript_imported"
EVENT_TRANSCRIPT_IMPORT_REFUSED = "transcript_import_refused"
EVENT_TRANSCRIPT_VERIFIED = "transcript_verified"
EVENT_TRANSCRIPT_UNVERIFIED = "transcript_unverified"
EVENT_TRANSCRIPT_REDACTED = "transcript_redacted"
EVENT_TRANSCRIPT_REDACTION_PURGED = "transcript_redaction_purged"
EVENT_TRANSCRIPT_REDACTION_UNDONE = "transcript_redaction_undone"
EVENT_SPEAKER_MAPPED = "speaker_mapped"
#: The audit events of a chat, written through the ``Journal`` port under these names.
EVENT_CONVERSATION_CONNECTED = "conversation_connected"
EVENT_CONVERSATION_UPDATED = "conversation_updated"
EVENT_CONVERSATION_DELETED = "conversation_deleted"
EVENT_LEGAL_HOLD_SET = "conversation_legal_hold_set"
EVENT_LEGAL_HOLD_CLEARED = "conversation_legal_hold_cleared"
EVENT_CONVERSATION_MEMBERS_CHANGED = "conversation_members_changed"
EVENT_CONVERSATION_PASSAGE_REDACTED = "conversation_passage_redacted"
EVENT_CONVERSATION_PASSAGE_DELETED = "conversation_passage_deleted"
EVENT_CONVERSATION_SPEAKER_MAPPED = "conversation_speaker_mapped"
EVENT_REQUEST_DISMISSED = "conversation_request_dismissed"
EVENT_REQUEST_REOPENED = "conversation_request_reopened"
EVENT_REQUEST_ISSUE_CREATED = "conversation_request_issue_created"
EVENT_REQUEST_SUGGESTION_DECIDED = "conversation_request_suggestion_decided"
#: The audit events of a source and of what it sends.
EVENT_SOURCE_CREATED = "conversation_source_created"
EVENT_SOURCE_UPDATED = "conversation_source_updated"
EVENT_SOURCE_PAUSED = "conversation_source_paused"
EVENT_CONNECT_CODE_CREATED = "conversation_connect_code_created"
EVENT_INGESTED = "conversation_ingested"
EVENT_INGEST_REFUSED = "conversation_ingest_refused"
EVENT_EDIT_SUPPRESSED = "conversation_edit_suppressed"
EVENT_NOTICE_POSTED = "conversation_notice_posted"
EVENT_HISTORY_IMPORTED = "conversation_history_imported"
#: The audit events of whose an account of a source is.
EVENT_ACCOUNT_LINKED = "chat_account_linked"
EVENT_ACCOUNT_UNLINKED = "chat_account_unlinked"
EVENT_LINK_CODE_CHECKED = "chat_link_code_checked"
EVENT_DO_NOT_RECORD_CHANGED = "chat_account_do_not_record_changed"

CODE_NOT_REVIEWABLE = "not_reviewable"

_policies: dict[str, ConversationPolicy] = {}


@dataclass(frozen=True, slots=True)
class ExpectedAccess:
    """Who should open a conversation, as its owner says: ``access`` and the members of one origin with their roles."""

    access: str
    origin: str
    roles: dict[int, str]


def not_reviewable() -> AppError:
    """422 ``not_reviewable``: the kind takes no import, edit, split, merge, delete or verify."""
    return AppError(
        code=CODE_NOT_REVIEWABLE, message=_("Only a meeting's transcript can be edited this way."), status_code=422
    )


class TranscriptOwner(Protocol):
    """The transcript state an owner keeps on its own row (a meeting does; a chat has none)."""

    @property
    def id(self) -> int: ...
    @property
    def project_id(self) -> int: ...
    @property
    def lock_version(self) -> int: ...

    status: str
    transcript_status: str
    verified_by_id: int | None
    verified_at: datetime | None
    transcript_warning_counts: dict[str, int] | None


class ConversationPolicy(Protocol):
    """See the module docstring."""

    kind: str
    #: The most passages one conversation holds; None for no cap.
    passage_cap: int | None
    #: ``text_origin`` of the passages an import stores.
    import_text_origin: str
    #: Whether the transcript is reviewed here: imported, edited, split, merged, deleted from, verified.
    reviewable: bool
    #: Whether passages are read in the order of their times; else by position.
    reads_by_time: bool

    async def owner(self, session: AsyncSession, conversation: Conversation) -> TranscriptOwner:
        """The record that owns *conversation* (404 when it is gone)."""
        ...

    async def lock_owner(self, session: AsyncSession, conversation: Conversation) -> TranscriptOwner:
        """The owner's row lock, with no access check (for tasks that act for nobody); 404 when it is gone."""
        ...

    async def begin_write(self, session: AsyncSession, conversation: Conversation, actor: User) -> TranscriptOwner:
        """Before a change: the access checks, the owner's row lock, then the conversation's row lock."""
        ...

    async def begin_import(
        self, session: AsyncSession, conversation: Conversation, actor: User, request: Request | None
    ) -> TranscriptOwner:
        """Before an import's write, after the parse: the full access check again, under both row locks."""
        ...

    async def confirm_after_write(self, session: AsyncSession, owner: TranscriptOwner, actor: User) -> None:
        """After a write: an agent's person must still be able to open the owner (else the write is undone)."""
        ...

    def passage_time(self, owner: TranscriptOwner, start_ms: int | None) -> datetime:
        """The ``occurred_at`` of a passage starting *start_ms* into the owner (None: no time)."""
        ...

    def base_time(self, owner: TranscriptOwner) -> datetime:
        """The time of a history row that concerns no one passage (an import, verify)."""
        ...

    async def audit(
        self,
        session: AsyncSession,
        owner: TranscriptOwner,
        actor: User,
        event: str,
        details: dict[str, Any],
    ) -> None:
        """Write the owner's audit event for the generic *event*; *details* never hold text."""
        ...

    async def audit_refusal(
        self,
        session: AsyncSession,
        owner: TranscriptOwner,
        actor: User,
        event: str,
        details: dict[str, Any],
    ) -> None:
        """Audit a refused attempt (generic *event*), throttled, never in the caller's transaction.

        The refusal rolls the caller's transaction back, so the row is written
        after the response or in a session of its own; *details* hold codes, never text.
        """
        ...

    async def announce(self, session: AsyncSession, owner: TranscriptOwner, actor: User, fields: list[str]) -> None:
        """Tell the owner's readers that its transcript changed (ids and field names only)."""
        ...

    async def announce_import(self, session: AsyncSession, owner: TranscriptOwner, actor: User) -> None:
        """Tell the owner's readers that a transcript was imported."""
        ...

    async def announce_speakers(self, session: AsyncSession, owner: TranscriptOwner, actor: User) -> None:
        """Tell the owner's readers that a speaker mapping changed."""
        ...

    def roster_user_clause(self, owner: TranscriptOwner, user_id: Any) -> ColumnElement[bool]:
        """True where *user_id* is on the owner's roster (speaker matching tries the roster first)."""
        ...

    def roster_external_clause(self, owner: TranscriptOwner, external_participant_id: Any) -> ColumnElement[bool]:
        """True where *external_participant_id* is on the owner's roster."""
        ...

    async def add_to_roster(self, session: AsyncSession, owner: TranscriptOwner, key: PersonKey, actor: User) -> bool:
        """Add a person to the owner's roster on purpose; whether a row was added."""
        ...

    async def prune_external_people(self, session: AsyncSession, owner: TranscriptOwner, ids: Sequence[int]) -> None:
        """External people *ids* lost a mention in the owner: delete those a restricted owner alone named."""
        ...

    async def expected_access(self, session: AsyncSession, conversation: Conversation) -> ExpectedAccess | None:
        """Who should open *conversation* now, from its owner; None when the owner is gone (the orphan sweep)."""
        ...


def register_policy(policy: ConversationPolicy) -> None:
    """Make *policy* the policy of its kind."""
    _policies[policy.kind] = policy


def policy_for(kind: str) -> ConversationPolicy:
    """The policy of conversations of *kind*; KeyError for a kind that has none."""
    policy = _policies.get(kind)
    if policy is None:
        ports.ensure_core()
        policy = _policies.get(kind)
    if policy is None:
        raise KeyError(f"no policy for conversations of kind {kind!r}")
    return policy
