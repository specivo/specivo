"""Web router — serves HTML pages (excluded from OpenAPI schema)."""

from fastapi import APIRouter

from specivo.web.calendar_feeds import router as calendar_feed_route
from specivo.web.pages.admin import router as admin_pages
from specivo.web.pages.admin_agent_issues import router as admin_agent_issue_pages
from specivo.web.pages.admin_ai_model_prices import router as admin_ai_model_price_pages
from specivo.web.pages.admin_audit import router as admin_audit_pages
from specivo.web.pages.admin_conversations import router as admin_conversations_pages
from specivo.web.pages.admin_conversations_erasure import router as admin_conversations_erasure_pages
from specivo.web.pages.admin_conversations_notice import router as admin_conversations_notice_pages
from specivo.web.pages.admin_conversations_retention import router as admin_conversations_retention_pages
from specivo.web.pages.admin_conversations_sources import router as admin_conversations_source_pages
from specivo.web.pages.admin_exchange_rates import router as admin_exchange_rate_pages
from specivo.web.pages.admin_external_images import router as admin_external_images_pages
from specivo.web.pages.admin_inbound_mail import router as admin_inbound_mail_pages
from specivo.web.pages.admin_inbound_mail_messages import router as admin_inbound_mail_message_pages
from specivo.web.pages.admin_inbound_mail_sources import router as admin_inbound_mail_source_pages
from specivo.web.pages.admin_meeting_media import router as admin_meeting_media_pages
from specivo.web.pages.admin_roles import router as admin_role_pages
from specivo.web.pages.admin_settings import router as admin_settings_pages
from specivo.web.pages.admin_speech import router as admin_speech_pages
from specivo.web.pages.admin_sso import router as admin_sso_pages
from specivo.web.pages.agent_sessions import router as agent_session_pages
from specivo.web.pages.ai_billing_accounts import router as ai_billing_account_pages
from specivo.web.pages.ai_company_plans import router as ai_company_plan_pages
from specivo.web.pages.ai_issue_usage import router as ai_issue_usage_pages
from specivo.web.pages.ai_reimbursement_claims import router as ai_reimbursement_claim_pages
from specivo.web.pages.ai_spend_reports import router as ai_spend_report_pages
from specivo.web.pages.ai_subscriptions import router as ai_subscription_pages
from specivo.web.pages.ai_usage import router as ai_usage_pages
from specivo.web.pages.auth import router as auth_pages
from specivo.web.pages.calendar import router as calendar_pages
from specivo.web.pages.calendar_feeds import router as calendar_feed_pages
from specivo.web.pages.chat_accounts import router as chat_account_pages
from specivo.web.pages.clients import router as client_pages
from specivo.web.pages.connected_accounts import router as connected_account_pages
from specivo.web.pages.conversation_reports import router as conversation_report_pages
from specivo.web.pages.conversation_requests import router as conversation_request_pages
from specivo.web.pages.conversations import router as conversation_pages
from specivo.web.pages.dashboard import router as dashboard_pages
from specivo.web.pages.decision_actions import router as decision_action_pages
from specivo.web.pages.decisions import router as decision_pages
from specivo.web.pages.email_change import router as email_change_pages
from specivo.web.pages.external_image_copies import router as external_image_copies_pages
from specivo.web.pages.glossary import router as glossary_pages
from specivo.web.pages.glossary_actions import router as glossary_action_pages
from specivo.web.pages.hermes_receivers import router as hermes_receiver_pages
from specivo.web.pages.issue_agents import router as issue_agent_pages
from specivo.web.pages.issues import router as issue_pages
from specivo.web.pages.issues import short_router as issue_short_pages
from specivo.web.pages.knowledge_health import router as knowledge_health_pages
from specivo.web.pages.meeting_series import router as meeting_series_pages
from specivo.web.pages.meeting_speech import router as meeting_speech_pages
from specivo.web.pages.meeting_transcript import router as meeting_transcript_pages
from specivo.web.pages.meetings import router as meeting_pages
from specivo.web.pages.notifications import router as notification_pages
from specivo.web.pages.projects import router as project_pages
from specivo.web.pages.recurring import router as recurring_pages
from specivo.web.pages.search import router as search_pages
from specivo.web.pages.sprints import router as sprint_pages
from specivo.web.pages.sso import router as sso_pages
from specivo.web.pages.time import router as time_pages
from specivo.web.pages.timeline import router as timeline_pages
from specivo.web.pages.wiki import router as wiki_pages
from specivo.web.partials.boards import router as board_partials
from specivo.web.partials.context import router as context_partials
from specivo.web.partials.conversation_quotes import router as conversation_quote_partials
from specivo.web.partials.conversation_requests import router as conversation_request_partials
from specivo.web.partials.conversations import router as conversation_partials
from specivo.web.partials.dashboard import router as dashboard_partials
from specivo.web.partials.evidence_trail import router as evidence_trail_partials
from specivo.web.partials.issues import router as issue_partials
from specivo.web.partials.links import router as link_partials
from specivo.web.partials.meeting_proposals import router as meeting_proposal_partials
from specivo.web.partials.meetings import router as meeting_partials
from specivo.web.partials.notifications import router as notification_partials
from specivo.web.partials.scheduling import router as scheduling_partials
from specivo.web.partials.typed_links import router as typed_link_partials

web_router = APIRouter(include_in_schema=False)

# The public calendar feed URL first: no sign-in, and no page route may shadow it.
web_router.include_router(calendar_feed_route)
web_router.include_router(dashboard_pages)
web_router.include_router(notification_pages)
web_router.include_router(auth_pages)
web_router.include_router(sso_pages)
web_router.include_router(connected_account_pages)
web_router.include_router(chat_account_pages)
web_router.include_router(email_change_pages)
web_router.include_router(hermes_receiver_pages)
web_router.include_router(calendar_feed_pages)
web_router.include_router(calendar_pages)
web_router.include_router(timeline_pages)
web_router.include_router(meeting_pages)
web_router.include_router(meeting_transcript_pages)
web_router.include_router(meeting_speech_pages)
web_router.include_router(meeting_partials)
web_router.include_router(meeting_proposal_partials)
web_router.include_router(conversation_quote_partials)
web_router.include_router(meeting_series_pages)
web_router.include_router(conversation_pages)
web_router.include_router(conversation_partials)
web_router.include_router(conversation_request_pages)
web_router.include_router(conversation_request_partials)
web_router.include_router(conversation_report_pages)
# Before the project and admin pages, whose paths could otherwise match first.
web_router.include_router(ai_spend_report_pages)
web_router.include_router(ai_issue_usage_pages)
web_router.include_router(issue_agent_pages)
web_router.include_router(agent_session_pages)
web_router.include_router(project_pages)
web_router.include_router(wiki_pages)
web_router.include_router(knowledge_health_pages)
web_router.include_router(glossary_pages)
web_router.include_router(glossary_action_pages)
web_router.include_router(decision_pages)
web_router.include_router(decision_action_pages)
web_router.include_router(issue_pages)
web_router.include_router(issue_short_pages)
web_router.include_router(issue_partials)
web_router.include_router(link_partials)
web_router.include_router(typed_link_partials)
web_router.include_router(context_partials)
web_router.include_router(evidence_trail_partials)
web_router.include_router(dashboard_partials)
web_router.include_router(notification_partials)
web_router.include_router(board_partials)
web_router.include_router(scheduling_partials)
web_router.include_router(sprint_pages)
web_router.include_router(recurring_pages)
web_router.include_router(time_pages)
web_router.include_router(search_pages)
web_router.include_router(admin_pages)
web_router.include_router(admin_audit_pages)
web_router.include_router(admin_settings_pages)
web_router.include_router(admin_external_images_pages)
web_router.include_router(external_image_copies_pages)
web_router.include_router(admin_agent_issue_pages)
web_router.include_router(admin_role_pages)
web_router.include_router(admin_sso_pages)
web_router.include_router(admin_exchange_rate_pages)
web_router.include_router(admin_meeting_media_pages)
web_router.include_router(admin_speech_pages)
web_router.include_router(admin_conversations_pages)
web_router.include_router(admin_conversations_source_pages)
web_router.include_router(admin_conversations_notice_pages)
web_router.include_router(admin_conversations_retention_pages)
web_router.include_router(admin_conversations_erasure_pages)
web_router.include_router(client_pages)
web_router.include_router(admin_inbound_mail_pages)
web_router.include_router(admin_inbound_mail_source_pages)
web_router.include_router(admin_inbound_mail_message_pages)
web_router.include_router(admin_ai_model_price_pages)
web_router.include_router(ai_subscription_pages)
web_router.include_router(ai_company_plan_pages)
web_router.include_router(ai_billing_account_pages)
web_router.include_router(ai_reimbursement_claim_pages)
web_router.include_router(ai_usage_pages)
