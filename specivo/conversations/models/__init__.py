"""The models of schema ``conv``; importing this package registers them with the metadata."""

from specivo.conversations.models.conversation import (
    Conversation,
    ConversationMember,
    MessageKey,
    ProjectCounter,
    Thread,
)
from specivo.conversations.models.excerpt import Excerpt, ExcerptPart
from specivo.conversations.models.message import PassageAttachment, PassageReaction
from specivo.conversations.models.passage import (
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
    Speaker,
)
from specivo.conversations.models.source import ConnectCode, IngestBatch, Source

__all__ = [
    "ConnectCode",
    "Conversation",
    "ConversationMember",
    "Excerpt",
    "ExcerptPart",
    "IngestBatch",
    "MessageKey",
    "Passage",
    "PassageAttachment",
    "PassageReaction",
    "PassageRedaction",
    "PassageRevision",
    "PassageRevisionOriginal",
    "ProjectCounter",
    "Source",
    "Speaker",
    "Thread",
]
