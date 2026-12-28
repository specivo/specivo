"""The models of schema ``conv``; importing this package registers them with the metadata."""

from specivo.conversations.models.conversation import (
    Conversation,
    ConversationMember,
    MessageKey,
    ProjectCounter,
    Thread,
)
from specivo.conversations.models.erasure import ErasureBlock, ErasureConversation, ErasureRequest
from specivo.conversations.models.excerpt import Excerpt, ExcerptPart
from specivo.conversations.models.history_import import HistoryImport, HistoryImportFile
from specivo.conversations.models.identity import ChatIdentity, IdentityMemory, LinkCode, MemberRemoval
from specivo.conversations.models.message import PassageAttachment, PassageReaction
from specivo.conversations.models.notice import NoticeText
from specivo.conversations.models.passage import (
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
    Speaker,
)
from specivo.conversations.models.request import Request
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.conversations.models.search import PassageChunk, PassageEmbedding
from specivo.conversations.models.source import ConnectCode, IngestBatch, Source

__all__ = [
    "ChatIdentity",
    "ConnectCode",
    "Conversation",
    "ConversationMember",
    "ErasureBlock",
    "ErasureConversation",
    "ErasureRequest",
    "Excerpt",
    "ExcerptPart",
    "HistoryImport",
    "HistoryImportFile",
    "IdentityMemory",
    "IngestBatch",
    "LinkCode",
    "MemberRemoval",
    "MessageKey",
    "NoticeText",
    "Passage",
    "PassageAttachment",
    "PassageChunk",
    "PassageEmbedding",
    "PassageReaction",
    "PassageRedaction",
    "PassageRevision",
    "PassageRevisionOriginal",
    "ProjectCounter",
    "Request",
    "RequestSuggestion",
    "Source",
    "Speaker",
    "Thread",
]
