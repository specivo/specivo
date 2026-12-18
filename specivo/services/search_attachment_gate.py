"""Search's gate for an administrator's hits among comment files: the search form of ``attachment_view_rules``.

A file on a comment reaches an administrator's search results only when the
comment's issue is in a project with issue tracking on, or when the
comment's wiki page is live (not in the trash) in a project with the wiki on
(``wiki_read_rule``). Without it every comment file was a hit for an
administrator, whatever the module switches and the trash said.
"""

from __future__ import annotations

from specivo.services.search_decisions import ISSUE_GATE
from specivo.services.search_module_gate import WIKI_GATE


def admin_comment_file_sql(attachment: str) -> str:
    """A predicate over the ``attachments`` row aliased *attachment* (a comment's file), for an administrator.

    The subquery's aliases are derived from *attachment*, so the predicate can
    sit in several branches of one statement.
    """
    j, ji, jp, jw = (f"{attachment}_{suffix}" for suffix in ("j", "ji", "jp", "jw"))
    return (
        f"EXISTS (SELECT 1 FROM journals {j}"  # noqa: S608 - aliases and gates built here, no user input
        f" LEFT JOIN issues {ji} ON {ji}.id = {j}.issue_id"
        f" LEFT JOIN wiki_pages {jp} ON {jp}.id = {j}.wiki_page_id AND {jp}.deleted_at IS NULL"
        f" LEFT JOIN wikis {jw} ON {jw}.id = {jp}.wiki_id"
        f" WHERE {j}.id = {attachment}.container_id"
        f" AND (({ji}.id IS NOT NULL AND {ISSUE_GATE.sql(f'{ji}.project_id')})"
        f" OR ({jw}.id IS NOT NULL AND {WIKI_GATE.sql(f'{jw}.project_id')})))"
    )


__all__ = ["admin_comment_file_sql"]
