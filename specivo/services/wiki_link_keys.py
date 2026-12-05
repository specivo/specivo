"""Which project each ``[[KEY:Page]]`` link and ``wiki:KEY/slug`` mention of a text goes to, for one reader.

The renderer is synchronous and reads no database, so a page handler asks
here first, as it asks ``IssueService.resolve_known_issue_refs`` for
``KEY-123`` tokens, and passes the answer to the ``wiki_markdown`` filter
(template context ``wiki_link_keys``) or to ``render_wiki_markdown``.

The answer maps each key as written (upper case) that names a project
(``project_keys``: a current key or a retired key of a renamed project) to the
key its links use:

- the project's current key when the reader may read its wiki: ``view_wiki``
  with the wiki module on, the API key's project limit included (the check of
  ``resolve_refs``, :func:`~specivo.services.ref_resolution.readable_wiki_projects`);
- the key as written otherwise, so the link looks exactly like a link to a
  page that does not exist in that wiki: the reader learns nothing about the
  project's pages, nor the current key behind a retired one.

A key that names no project is left out, and ``[[Word: rest]]`` stays a page
title of the text's own wiki. See :mod:`specivo.services.markdown_wiki_links`.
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
    reader's wiki access (``readable_wiki_projects``); nothing for a text
    without.
    """
    candidates = wiki_link_key_candidates(texts)
    if not candidates:
        return {}
    projects = await resolve_project_keys(session, candidates)
    if not projects:
        return {}
    readable = await readable_wiki_projects(session, reader, {project.id for project in projects.values()})
    return {asked: project.key if project.id in readable else asked for asked, project in projects.items()}
