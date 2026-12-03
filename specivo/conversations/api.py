"""The facade of conversations: what core code may use (with :mod:`specivo.conversations.schemas`).

Containers (:mod:`~specivo.conversations.services.conversation_service`):
create, get, lock, delete, purge a project's, and keep the members. The
passage services (import, review, redaction, speakers, history, passage links)
are re-exported here, so core never reaches into the package's modules.
Policies of the kinds (:mod:`~specivo.conversations.policy`) register here.
"""

from __future__ import annotations

from specivo.conversations.models.conversation import (
    ACCESS_MEMBERS,
    ACCESS_PROJECT,
    KIND_MEETING,
    ORIGIN_MEETING_ROSTER,
    ROLE_MEMBER,
    ROLE_OWNER,
    Conversation,
)
from specivo.conversations.models.passage import Speaker
from specivo.conversations.policy import (
    EVENT_SPEAKER_MAPPED,
    EVENT_TRANSCRIPT_IMPORTED,
    EVENT_TRANSCRIPT_REDACTED,
    EVENT_TRANSCRIPT_UNVERIFIED,
    EVENT_TRANSCRIPT_VERIFIED,
    ConversationPolicy,
    PersonKey,
    TranscriptOwner,
    policy_for,
    register_policy,
)
from specivo.conversations.services import passage_link_reads, transcript_redaction
from specivo.conversations.services.conversation_service import (
    create,
    delete_conversation,
    forget_user_statements,
    get,
    ids_of_project,
    lock,
    lock_project,
    members,
    purge_project,
    replace_members,
)
from specivo.conversations.services.passage_link_service import PassageLinkService
from specivo.conversations.services.passage_revisions import RevisionReader
from specivo.conversations.services.speaker_service import SpeakerService
from specivo.conversations.services.transcript_redaction import can_see_redacted, has_redactions
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import (
    PassageFilters,
    TranscriptService,
    TranscriptUpload,
    release_connection,
)

__all__ = [
    "ACCESS_MEMBERS",
    "ACCESS_PROJECT",
    "EVENT_SPEAKER_MAPPED",
    "EVENT_TRANSCRIPT_IMPORTED",
    "EVENT_TRANSCRIPT_REDACTED",
    "EVENT_TRANSCRIPT_UNVERIFIED",
    "EVENT_TRANSCRIPT_VERIFIED",
    "KIND_MEETING",
    "ORIGIN_MEETING_ROSTER",
    "ROLE_MEMBER",
    "ROLE_OWNER",
    "Conversation",
    "ConversationPolicy",
    "PassageFilters",
    "PassageLinkService",
    "PersonKey",
    "RevisionReader",
    "Speaker",
    "SpeakerService",
    "TranscriptOwner",
    "TranscriptReviewService",
    "TranscriptService",
    "TranscriptUpload",
    "can_see_redacted",
    "create",
    "delete_conversation",
    "forget_user_statements",
    "get",
    "has_redactions",
    "ids_of_project",
    "lock",
    "lock_project",
    "members",
    "passage_link_reads",
    "policy_for",
    "purge_project",
    "register_policy",
    "release_connection",
    "replace_members",
    "transcript_redaction",
]
