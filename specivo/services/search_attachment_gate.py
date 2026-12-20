"""Shared attachment container joins for keyword and semantic search.

Only issues, live wiki pages and their comments supply an owning project.
Meeting recordings and other container types cannot match these joins.
"""

CONTAINER_JOINS = """
    LEFT JOIN journals aj ON att.container_type = 'Journal' AND aj.id = att.container_id
    LEFT JOIN issues ai ON ai.id = CASE att.container_type
        WHEN 'Issue' THEN att.container_id WHEN 'Journal' THEN aj.issue_id END
    LEFT JOIN wiki_pages awp ON awp.id = CASE att.container_type
        WHEN 'WikiPage' THEN att.container_id WHEN 'Journal' THEN aj.wiki_page_id END
    LEFT JOIN wikis aw ON aw.id = awp.wiki_id
"""

PROJECT_ID = "COALESCE(ai.project_id, aw.project_id)"
TITLE = "COALESCE(ai.project_key || '-' || ai.sequence_number, awp.title)"
