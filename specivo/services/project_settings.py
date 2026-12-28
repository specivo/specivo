"""Translate project update fields to project settings keys."""

from typing import Any

from specivo.core.constants import MEETING_MEDIA_RETENTION_SETTING
from specivo.schemas.knowledge_health import KNOWLEDGE_HEALTH_SETTING, TYPED_LINK_HINTS_SETTING
from specivo.schemas.project import ProjectUpdate
from specivo.schemas.speech_jobs import SPEECH_SETTING
from specivo.services.branch_name import BRANCH_NAME_SETTINGS_KEY
from specivo.services.computed_metadata_service import COMPUTED_METADATA_SETTINGS_KEY
from specivo.services.conversation_request_settings import SETTINGS as REQUEST_SETTINGS
from specivo.services.conversation_request_settings import WORKING_HOURS_SETTING
from specivo.services.conversation_retention import settings_change as retention_change
from specivo.services.cross_project_suggestions import SETTING as CROSS_PROJECT_SETTING
from specivo.services.entity_link_nodes import GRAPH_METADATA_KEYS_SETTING
from specivo.services.entity_link_people import PEOPLE_EDGES_SETTING
from specivo.services.mail_reply_settings import PROJECT_REPLY_BY_EMAIL
from specivo.services.search_impressions import PROJECT_SETTING_KEY as SEARCH_IMPRESSIONS_SETTING
from specivo.services.similar_issues import SIMILAR_ISSUES_PROJECT_KEY


def _plain_settings() -> tuple[tuple[str, str], ...]:
    """(``ProjectUpdate`` field, ``project.settings`` key) of the settings stored as given."""
    from specivo.services.concept_extraction import RUN_LIMIT_SETTING
    from specivo.services.concept_extraction import THRESHOLD_SETTING as CONCEPT_THRESHOLD_SETTING
    from specivo.services.link_suggestion_policy import KEYWORD_THRESHOLD_SETTING, METHOD_SETTING
    from specivo.services.link_suggestion_service import THRESHOLD_SETTING
    from specivo.services.provenance import AGENT_CONFIRM_SETTING

    return (
        ("computed_metadata", COMPUTED_METADATA_SETTINGS_KEY),
        ("similar_issues", SIMILAR_ISSUES_PROJECT_KEY),
        ("typed_link_hints", TYPED_LINK_HINTS_SETTING),
        ("graph_metadata_keys", GRAPH_METADATA_KEYS_SETTING),
        ("similar_links_threshold", THRESHOLD_SETTING),
        ("similar_links_method", METHOD_SETTING),
        (CROSS_PROJECT_SETTING, CROSS_PROJECT_SETTING),
        ("similar_links_keyword_threshold", KEYWORD_THRESHOLD_SETTING),
        ("concept_confidence_threshold", CONCEPT_THRESHOLD_SETTING),
        ("concept_extraction_run_limit", RUN_LIMIT_SETTING),
        ("meeting_media_retention_days", MEETING_MEDIA_RETENTION_SETTING),
        ("ai_agent_confirm", AGENT_CONFIRM_SETTING),
        ("graph_people_edges", PEOPLE_EDGES_SETTING),
        *((name, name) for name in REQUEST_SETTINGS),
    )


def build_settings_changes(data: ProjectUpdate) -> dict[str, Any]:
    """The ``project.settings`` entries a partial update replaces."""
    changes = {key: getattr(data, field) for field, key in _plain_settings() if getattr(data, field) is not None}
    if data.branch_name is not None:
        changes[BRANCH_NAME_SETTINGS_KEY] = data.branch_name.model_dump()
    if data.knowledge_health is not None:
        changes[KNOWLEDGE_HEALTH_SETTING] = data.knowledge_health.model_dump()
    if data.working_hours is not None:
        changes[WORKING_HOURS_SETTING] = data.working_hours.model_dump(mode="json")
    if data.speech is not None:
        changes[SPEECH_SETTING] = data.speech.model_dump()
    if "search_impressions" in data.model_fields_set:
        # An explicit null puts the project back on the default for its visibility.
        changes[SEARCH_IMPRESSIONS_SETTING] = data.search_impressions
    changes |= retention_change(data)
    if "reply_by_email" in data.model_fields_set:
        changes[PROJECT_REPLY_BY_EMAIL] = data.reply_by_email
    return changes
