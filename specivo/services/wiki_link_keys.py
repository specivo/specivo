"""Which project each ``[[KEY:Page]]`` link and ``wiki:KEY/slug`` mention of a text goes to, for one reader.

The renderer is synchronous and reads no database, so a page handler asks
here first, as it asks ``IssueService.resolve_known_issue_refs`` for
``KEY-123`` tokens, and passes the answer to the ``wiki_markdown`` filter
(template context ``wiki_link_keys``) or to ``render_wiki_markdown``.

The answer maps each key as written (upper case) that names a project whose
wiki the reader may read (``project_keys``: a current key or a retired key of
a renamed project; ``view_wiki`` with the wiki module on, the API key's
project limit included: the check of ``resolve_refs``,
:func:`~specivo.services.ref_resolution.readable_wiki_projects`) to the
project's current key.

Every other key is left out, a project the reader may not read exactly like a
key no project has: ``[[KEY:rest]]`` stays a page title of the text's own wiki
and a ``wiki:KEY/slug`` mention stays text. So the page tells the reader
nothing about such a project, not even that its key exists. See
:mod:`specivo.services.markdown_wiki_links`.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from specivo.services.markdown_wiki_links import wiki_link_key_candidates
from specivo.services.project_keys import resolve_project_keys
from specivo.services.ref_resolution import readable_wiki_projects


async def resolve_wiki_link_keys(session: AsyncSession, reader: User, *texts: str | None) -> dict[str, str]:
    """The key each written project key of *texts*' wiki links and mentions uses for *reader*; see the module.

    For a text with such links: one statement for the keys, then the
    reader's wiki access (``readable_wiki_projects``, whatever the keys name);
    nothing for a text without.
    """
    candidates = wiki_link_key_candidates(texts)
    if not candidates:
        return {}
    projects = await resolve_project_keys(session, candidates)
    # Asked even when no key names a project: an unknown key costs what a hidden one does.
    readable = await readable_wiki_projects(session, reader, {project.id for project in projects.values()})
    return {asked: project.key for asked, project in projects.items() if project.id in readable}
