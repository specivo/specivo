# Import all models here so that Alembic's autogenerate sees them
# when it inspects Base.metadata.
from specivo.models.agent_group import AgentGroup, AgentGroupMembership, GroupPolicy
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import (
    AgentSessionMark,
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.ai_billing_account import AiBillingAccount
from specivo.models.ai_model_price import AiModelPrice
from specivo.models.ai_provider import ProjectAiProvider
from specivo.models.ai_reimbursement_claim import AiReimbursementClaim, AiReimbursementClaimEntry
from specivo.models.ai_spend_budget import AiSpendBudget, AiSpendBudgetAlert
from specivo.models.ai_subscription import AiSubscription, AiSubscriptionMember, AiTool
from specivo.models.ai_usage_daily import AiUsageDaily
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.attachment import Attachment
from specivo.models.auth import ApiKey, RefreshToken
from specivo.models.base import Base, LockVersionMixin, TimestampMixin
from specivo.models.billing_rate import BillingRate
from specivo.models.calendar_feed import CalendarFeed
from specivo.models.client import Client, ClientProject
from specivo.models.concept import ConceptExtractionSource, ConceptMention, ConceptTerm, EntityConcept
from specivo.models.credential import CredentialAuditLog, ExternalSystem, IssuedCredential
from specivo.models.currency import Currency
from specivo.models.decision import Decision, DecisionDecider, DecisionLink
from specivo.models.entity_link import EntityLink
from specivo.models.exchange_rate import ExchangeRate
from specivo.models.external_image_copy import ExternalImageCopy
from specivo.models.hermes_receiver import HermesDelivery, HermesReceiver
from specivo.models.import_id_map import ImportIdMapping
from specivo.models.inbound_mail import InboundMailAlert, InboundMessage, InboundReplyTombstone, MailSource
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredComment, MirroredIssue
from specivo.models.issue_source_ref import IssueSourceRef
from specivo.models.journal import Journal, JournalDetail
from specivo.models.knowledge_health import KnowledgeFindingDismissal
from specivo.models.link_source_digest import LinkSourceDigest
from specivo.models.link_suggestion import EntitySuggestion
from specivo.models.lookups import IssueCategory, IssuePriority, IssueStatus, Tracker
from specivo.models.maintenance_job import MaintenanceJob
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingLink, MeetingParticipant
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.meeting_proposal import MeetingProposal
from specivo.models.meeting_series import (
    MeetingSeries,
    MeetingSeriesParticipant,
    MeetingSeriesSpeaker,
    MeetingSeriesTopic,
)
from specivo.models.member import Member, MemberRole
from specivo.models.metadata_preset import MetadataPreset
from specivo.models.metadata_schema import MetadataSchema
from specivo.models.notification import Notification, NotificationPreference
from specivo.models.passage_link import PassageLink
from specivo.models.passage_quote_copy import PassageQuoteCopy
from specivo.models.project import EnabledModule, Project, ProjectKeyAlias, ProjectKeyRefreshRequest
from specivo.models.reaction import Mention, Reaction
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.relation import IssueRelation
from specivo.models.repository import (
    CiRun,
    Deployment,
    DevelopmentDetachment,
    IssueCommitLink,
    IssuePullRequestLink,
    IssueReleaseLink,
    PullRequest,
    PullRequestReview,
    RepositoryCommit,
    RepositoryDelivery,
    RepositoryIntegration,
    RepositoryRelease,
)
from specivo.models.role import Role
from specivo.models.saved_filter import SavedFilter
from specivo.models.scim import ScimResource
from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.models.search_impression import SearchImpression
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.setting import Setting
from specivo.models.speech_connection import SpeechConnection
from specivo.models.speech_job import SpeechJob
from specivo.models.sprint import Sprint
from specivo.models.sso import SsoGroupMapping, SsoProvider, UserIdentity
from specivo.models.tag import Tag, TagLink
from specivo.models.time_entry import ActiveTimer, TimeEntry, TimeEntryActivity
from specivo.models.user import User
from specivo.models.user_group import UserGroup, UserGroupMember
from specivo.models.version import Version
from specivo.models.watcher import Watcher
from specivo.models.webhook import Webhook, WebhookDelivery
from specivo.models.wiki import Wiki, WikiContent, WikiPage, WikiRedirect
from specivo.models.workflow import WorkflowFieldRule, WorkflowTransition

__all__ = [
    "KnowledgeFindingDismissal",
    "MeetingActionItem",
    "MeetingProposal",
    "AgentGroup",
    "AgentGroupMembership",
    "AgentSession",
    "AiBillingAccount",
    "AiModelPrice",
    "AiReimbursementClaim",
    "AiReimbursementClaimEntry",
    "AiSpendBudget",
    "AiSpendBudgetAlert",
    "AiSubscription",
    "AiSubscriptionMember",
    "AiTool",
    "AiUsageDaily",
    "AiUsageEntry",
    "AgentWorkActivity",
    "AgentSessionMark",
    "AgentWorkSession",
    "AgentWorkSessionConnection",
    "AgentWorkSessionIssue",
    "BillingRate",
    "CalendarFeed",
    "Base",
    "HermesDelivery",
    "HermesReceiver",
    "InboundMailAlert",
    "InboundMessage",
    "InboundReplyTombstone",
    "LockVersionMixin",
    "TimestampMixin",
    "ActiveTimer",
    "ApiKey",
    "RefreshToken",
    "Attachment",
    "Currency",
    "ImportIdMapping",
    "IssueSourceRef",
    "MirroredComment",
    "MirroredIssue",
    "Issue",
    "IssueCommitLink",
    "IssuePullRequestLink",
    "CiRun",
    "Deployment",
    "DevelopmentDetachment",
    "IssueReleaseLink",
    "PullRequestReview",
    "RepositoryRelease",
    "PullRequest",
    "Journal",
    "JournalDetail",
    "IssueCategory",
    "IssuePriority",
    "IssueStatus",
    "IssueRelation",
    "RepositoryCommit",
    "RepositoryDelivery",
    "RepositoryIntegration",
    "Mention",
    "Reaction",
    "RecurrenceException",
    "RecurringPattern",
    "MetadataPreset",
    "MetadataSchema",
    "Notification",
    "NotificationPreference",
    "SavedFilter",
    "ScimResource",
    "EmbeddingModel",
    "SearchChunk",
    "SearchImpression",
    "SearchSource",
    "SecurityAuditLog",
    "TimeEntry",
    "TimeEntryActivity",
    "Tracker",
    "GroupPolicy",
    "EnabledModule",
    "EntityLink",
    "EntitySuggestion",
    "LinkSourceDigest",
    "MailSource",
    "MaintenanceJob",
    "EntityConcept",
    "ConceptMention",
    "ConceptTerm",
    "Client",
    "ClientProject",
    "ConceptExtractionSource",
    "ProjectAiProvider",
    "ExchangeRate",
    "ExternalImageCopy",
    "ExternalParticipant",
    "ProjectKeyAlias",
    "ProjectKeyRefreshRequest",
    "Decision",
    "DecisionDecider",
    "DecisionLink",
    "Meeting",
    "MeetingLink",
    "MeetingParticipant",
    "MeetingSeries",
    "MeetingSeriesParticipant",
    "MeetingSeriesSpeaker",
    "MeetingSeriesTopic",
    "PassageLink",
    "PassageQuoteCopy",
    "Member",
    "MemberRole",
    "Project",
    "Role",
    "Setting",
    "SpeechConnection",
    "SpeechJob",
    "Sprint",
    "SsoGroupMapping",
    "SsoProvider",
    "Tag",
    "TagLink",
    "User",
    "UserGroup",
    "UserGroupMember",
    "UserIdentity",
    "Version",
    "Watcher",
    "Webhook",
    "WebhookDelivery",
    "Wiki",
    "WikiContent",
    "WikiPage",
    "WikiRedirect",
    "CredentialAuditLog",
    "ExternalSystem",
    "IssuedCredential",
    "WorkflowFieldRule",
    "WorkflowTransition",
]

# Registers the session events that keep search chunks and the entity link
# graph in step with content. Imported here, after every model, so that any
# process that loads the models (api, worker, CLI, tests) indexes the same way.
# The conversation models (schema ``conv``) join the metadata here, so Alembic and the
# drift check see them; they are imported from their own package, never through this module.
# The vector tables join it the same way: only specivo.search.vectors may use them.
import specivo.conversations.models
import specivo.models.vectors
import specivo.services.entity_link_index
import specivo.services.search_index_service  # noqa: F401
