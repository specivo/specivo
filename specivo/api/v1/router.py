"""API v1 router — aggregates all sub-routers.

Routes include: auth, issues, journals, reactions, saved filters, bulk
operations, notifications (inbox + preferences), wiki, search, outgoing
webhooks, and admin (including the security audit log).

A router module that is not included here (such as ``billing_rates``) is not
served; a plugin may add routes of its own through ``get_routers()``.
"""

from fastapi import APIRouter

from specivo.api.v1.admin.agent_issues import router as admin_agent_issues_router
from specivo.api.v1.admin.audit import router as admin_audit_router
from specivo.api.v1.admin.conversation_erasure import router as admin_conversation_erasure_router
from specivo.api.v1.admin.conversation_notices import router as admin_conversation_notices_router
from specivo.api.v1.admin.conversation_retention import router as admin_conversation_retention_router
from specivo.api.v1.admin.email import router as admin_email_router
from specivo.api.v1.admin.embedding_models import router as admin_embedding_models_router
from specivo.api.v1.admin.inbound_mail import router as admin_inbound_mail_router
from specivo.api.v1.admin.mail_sources import router as admin_mail_sources_router
from specivo.api.v1.admin.maintenance_jobs import router as admin_maintenance_jobs_router
from specivo.api.v1.admin.meeting_media import router as admin_meeting_media_router
from specivo.api.v1.admin.metadata_presets import router as admin_metadata_presets_router
from specivo.api.v1.admin.metadata_schemas import router as admin_metadata_schemas_router
from specivo.api.v1.admin.projects import router as admin_projects_router
from specivo.api.v1.admin.roles import router as admin_roles_router
from specivo.api.v1.admin.settings import router as admin_settings_router
from specivo.api.v1.admin.speech import router as admin_speech_router
from specivo.api.v1.admin.sso import router as admin_sso_router
from specivo.api.v1.admin.user_groups import router as admin_user_groups_router
from specivo.api.v1.admin.user_mail import router as admin_user_mail_router
from specivo.api.v1.admin.users import router as admin_users_router
from specivo.api.v1.admin.workflows import router as admin_workflows_router
from specivo.api.v1.admin_ai_usage import router as admin_ai_usage_router
from specivo.api.v1.agenda import router as agenda_router
from specivo.api.v1.agent_activity_ingest import router as agent_activity_ingest_router
from specivo.api.v1.agent_sessions import router as agent_sessions_router
from specivo.api.v1.ai_billing_accounts import router as ai_billing_accounts_router
from specivo.api.v1.ai_model_prices import router as ai_model_prices_router
from specivo.api.v1.ai_reimbursement_claims import router as ai_reimbursement_claims_router
from specivo.api.v1.ai_spend_budgets import router as ai_spend_budgets_router
from specivo.api.v1.ai_spend_reports import router as ai_spend_reports_router
from specivo.api.v1.ai_subscriptions import router as ai_subscriptions_router
from specivo.api.v1.ai_usage import router as ai_usage_router
from specivo.api.v1.ai_usage_ingest import router as ai_usage_ingest_router
from specivo.api.v1.api_keys import router as api_keys_router
from specivo.api.v1.attachments import router as attachments_router
from specivo.api.v1.auth import router as auth_router
from specivo.api.v1.calendar_feeds import router as calendar_feeds_router
from specivo.api.v1.chat_accounts import router as chat_accounts_router
from specivo.api.v1.chat_history import router as chat_history_router
from specivo.api.v1.clients import router as clients_router
from specivo.api.v1.concepts import router as concepts_router
from specivo.api.v1.context_pack import router as context_pack_router
from specivo.api.v1.conversation_reports import router as conversation_reports_router
from specivo.api.v1.conversation_requests import router as conversation_requests_router
from specivo.api.v1.conversation_sources import router as conversation_sources_router
from specivo.api.v1.conversation_suggestions import router as conversation_suggestions_router
from specivo.api.v1.conversations import router as conversations_router
from specivo.api.v1.currencies import router as currencies_router
from specivo.api.v1.decisions import router as decisions_router
from specivo.api.v1.evidence_trail import router as evidence_trail_router
from specivo.api.v1.excerpts import router as excerpts_router
from specivo.api.v1.exchange_rates import router as exchange_rates_router
from specivo.api.v1.external_participants import router as external_participants_router
from specivo.api.v1.glossary import router as glossary_router
from specivo.api.v1.hermes_events import router as hermes_events_router
from specivo.api.v1.hermes_receivers import router as hermes_receivers_router
from specivo.api.v1.inbound_mail import router as inbound_mail_router
from specivo.api.v1.issues import router as issues_router
from specivo.api.v1.journal_mail import router as journal_mail_router
from specivo.api.v1.knowledge_health import router as knowledge_health_router
from specivo.api.v1.link_graph_admin import router as link_graph_admin_router
from specivo.api.v1.link_suggestions import router as link_suggestions_router
from specivo.api.v1.links import router as links_router
from specivo.api.v1.markdown import router as markdown_router
from specivo.api.v1.meeting_legal_hold import router as meeting_legal_hold_router
from specivo.api.v1.meeting_media import router as meeting_media_router
from specivo.api.v1.meeting_outcomes import router as meeting_outcomes_router
from specivo.api.v1.meeting_proposals import router as meeting_proposals_router
from specivo.api.v1.meeting_series import router as meeting_series_router
from specivo.api.v1.meeting_speech import router as meeting_speech_router
from specivo.api.v1.meetings import router as meetings_router
from specivo.api.v1.metadata import router as metadata_router
from specivo.api.v1.notifications import router as notifications_router
from specivo.api.v1.passage_links import router as passage_links_router
from specivo.api.v1.projects import router as projects_router
from specivo.api.v1.reactions import router as reactions_router
from specivo.api.v1.realtime import router as realtime_router
from specivo.api.v1.recurring_patterns import router as recurring_patterns_router
from specivo.api.v1.refs import router as refs_router
from specivo.api.v1.relations import router as relations_router
from specivo.api.v1.repositories import router as repositories_router
from specivo.api.v1.saved_filters import router as saved_filters_router
from specivo.api.v1.scheduling import router as scheduling_router
from specivo.api.v1.search import router as search_router
from specivo.api.v1.search_admin import router as search_admin_router
from specivo.api.v1.speech_webhook import router as speech_webhook_router
from specivo.api.v1.sprints import router as sprints_router
from specivo.api.v1.tags import router as tags_router
from specivo.api.v1.time_entries import router as time_entries_router
from specivo.api.v1.timeline import router as timeline_router
from specivo.api.v1.users import router as users_router
from specivo.api.v1.versions import router as versions_router
from specivo.api.v1.webhooks import router as webhooks_router
from specivo.api.v1.who_knows import router as who_knows_router
from specivo.api.v1.wiki import router as wiki_router

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(auth_router, prefix="/auth", tags=["auth"])
api_router.include_router(api_keys_router, tags=["api-keys"])
api_router.include_router(projects_router)
api_router.include_router(issues_router)
api_router.include_router(relations_router)
api_router.include_router(scheduling_router)
api_router.include_router(agenda_router)
api_router.include_router(timeline_router)
api_router.include_router(calendar_feeds_router)
api_router.include_router(links_router)
api_router.include_router(who_knows_router)
api_router.include_router(context_pack_router)
api_router.include_router(link_suggestions_router)
api_router.include_router(refs_router)
api_router.include_router(concepts_router)
api_router.include_router(link_graph_admin_router)
api_router.include_router(versions_router)
api_router.include_router(recurring_patterns_router)
api_router.include_router(sprints_router)
api_router.include_router(meetings_router)
api_router.include_router(conversations_router)
api_router.include_router(chat_history_router)
api_router.include_router(conversation_requests_router)
api_router.include_router(conversation_suggestions_router)
api_router.include_router(conversation_reports_router)
api_router.include_router(clients_router)
api_router.include_router(conversation_sources_router)
api_router.include_router(chat_accounts_router)
api_router.include_router(decisions_router)
api_router.include_router(knowledge_health_router)
api_router.include_router(glossary_router)
api_router.include_router(passage_links_router)
api_router.include_router(excerpts_router)
api_router.include_router(meeting_outcomes_router)
api_router.include_router(meeting_legal_hold_router)
api_router.include_router(meeting_proposals_router)
api_router.include_router(meeting_media_router)
api_router.include_router(meeting_speech_router)
api_router.include_router(meeting_series_router)
api_router.include_router(external_participants_router)
api_router.include_router(tags_router)
api_router.include_router(attachments_router)
api_router.include_router(time_entries_router)
api_router.include_router(webhooks_router)
api_router.include_router(repositories_router)
api_router.include_router(admin_settings_router)
api_router.include_router(currencies_router)
api_router.include_router(exchange_rates_router)
api_router.include_router(ai_model_prices_router)
api_router.include_router(ai_subscriptions_router)
api_router.include_router(ai_billing_accounts_router)
api_router.include_router(ai_reimbursement_claims_router)
api_router.include_router(ai_spend_budgets_router)
api_router.include_router(admin_ai_usage_router)
api_router.include_router(ai_usage_ingest_router)
api_router.include_router(agent_activity_ingest_router)
# Before the entries: /ai-usage/report/ is matched before /ai-usage/{entry_id}/.
api_router.include_router(ai_spend_reports_router)
# After the ingest: /ai-usage/ingest/ is matched before /ai-usage/{entry_id}/.
api_router.include_router(ai_usage_router)
api_router.include_router(wiki_router)
api_router.include_router(search_router)
api_router.include_router(search_admin_router)
api_router.include_router(admin_workflows_router)
api_router.include_router(notifications_router)
api_router.include_router(realtime_router)
api_router.include_router(reactions_router)
api_router.include_router(saved_filters_router)
api_router.include_router(admin_embedding_models_router)
api_router.include_router(admin_maintenance_jobs_router)
api_router.include_router(admin_meeting_media_router)
api_router.include_router(admin_speech_router)
api_router.include_router(users_router)
api_router.include_router(agent_sessions_router)
api_router.include_router(evidence_trail_router)
api_router.include_router(hermes_events_router)
api_router.include_router(speech_webhook_router)
api_router.include_router(inbound_mail_router)
api_router.include_router(admin_mail_sources_router)
api_router.include_router(admin_conversation_notices_router)
api_router.include_router(admin_conversation_retention_router)
api_router.include_router(admin_conversation_erasure_router)
api_router.include_router(admin_inbound_mail_router)
api_router.include_router(admin_user_mail_router)
api_router.include_router(journal_mail_router)
api_router.include_router(hermes_receivers_router)
api_router.include_router(admin_users_router)
api_router.include_router(admin_agent_issues_router)
api_router.include_router(admin_user_groups_router)
api_router.include_router(admin_roles_router)
api_router.include_router(admin_sso_router)
api_router.include_router(admin_projects_router)
api_router.include_router(admin_email_router)
api_router.include_router(admin_audit_router)
api_router.include_router(admin_metadata_presets_router)
api_router.include_router(admin_metadata_schemas_router)
api_router.include_router(metadata_router)
api_router.include_router(markdown_router)
