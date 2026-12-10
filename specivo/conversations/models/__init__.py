"""The models of schema ``conv``; importing this package registers them with the metadata."""

from specivo.conversations.models.conversation import (
    Conversation,
    ConversationMember,
    MessageKey,
    ProjectCounter,
    Thread,
)
from specivo.conversations.models.excerpt import Excerpt, ExcerptPart
from specivo.conversations.models.passage import (
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
    Speaker,
)

__all__ = [
    "Conversation",
    "ConversationMember",
    "Excerpt",
    "ExcerptPart",
    "MessageKey",
    "Passage",
    "PassageRedaction",
    "PassageRevision",
    "PassageRevisionOriginal",
    "ProjectCounter",
    "Speaker",
    "Thread",
]
