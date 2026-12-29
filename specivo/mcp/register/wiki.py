"""Wiki pages: read, list, create, edit, append, sections, metadata, delete and restore."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.wiki import (
    _append_wiki,
    _create_wiki,
    _delete_wiki,
    _edit_wiki,
    _list_wiki_pages,
    _read_wiki,
    _read_wiki_section,
    _replace_wiki_section,
    _restore_wiki,
    _update_wiki_metadata,
)
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_read_wiki"],
    summary=(
        "Read a wiki page by slug (from specivo_list_wiki_pages), with its links and backlinks. search= returns one "
        "section; metadata_only=true skips the body."
    ),
    params={
        "slug": "Wiki page slug from specivo_list_wiki_pages.",
    },
)
async def specivo_read_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug from list_wiki_pages, e.g. 'architecture-overview'.")],
    metadata_only: Annotated[bool, Field(description="If true, skip body content to save tokens.")] = False,
    search: Annotated[str | None, Field(description="Return only the section containing this text.")] = None,
) -> str:
    """Read a wiki page by its slug.

    ``Links to:`` lists the issues, wiki pages and attachments the page links
    to, ``Linked from:`` (backlinks) the issues, comments and wiki pages that
    link to it, and ``Broken links:`` link targets that do not exist; only items
    you may see, at most 8 per line (then ``+N more: specivo_get_links``),
    titles cut at 60 characters. ``Possibly related`` (up to three suggested
    links labelled keyword or semantic) is left out with metadata_only=true. Pages of other projects' wikis
    (``[[KEY:Page]]`` links) are listed where you may read that wiki. Use specivo_get_links for more.
    Use specivo_list_wiki_pages to discover available slugs.
    Use search= to extract only the section containing specific text from long pages.
    """
    async with _get_session_and_user() as (session, user):
        return await _read_wiki(session, user, project_key, slug, metadata_only, search)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_wiki_pages"],
    summary="List a project's wiki pages: slug and title. Use the slug with the other wiki tools.",
)
async def specivo_list_wiki_pages(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List all wiki pages for a project.

    Returns slug and title for each page. Use the slug with specivo_read_wiki.
    """
    async with _get_session_and_user(replica_read=True) as (session, user):
        return await _list_wiki_pages(session, user, project_key)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_edit_wiki"],
    summary=(
        "Search-and-replace in a wiki page (first occurrence, exact text). Read the page first (specivo_read_wiki or "
        "specivo_read_wiki_section)."
    ),
)
async def specivo_edit_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    search_text: Annotated[str, Field(description="Exact text to find (first occurrence).")],
    replace_text: Annotated[str, Field(description="Replacement text.")],
) -> str:
    """Search-and-replace in wiki page content. Token-efficient editing.

    Replaces only the first occurrence. Returns an error message (not exception) if search_text is not found.
    Use specivo_read_wiki first to find the exact text.
    """
    async with _get_session_and_user() as (session, user):
        return await _edit_wiki(session, user, project_key, slug, search_text, replace_text)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_append_wiki"],
    summary=(
        "Append Markdown to a wiki page: position='end' (default) or 'after:## Heading' (inserted at the end of that "
        "section)."
    ),
    params={
        "position": "'end' or 'after:## Heading'.",
    },
)
async def specivo_append_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    text: Annotated[str, Field(description="Markdown text to append.")],
    position: Annotated[
        str,
        Field(description="Where to insert: 'end' (default) or 'after:## Heading Name' to insert after a section."),
    ] = "end",
) -> str:
    """Append text to a wiki page. Token-efficient for building large pages incrementally.

    Use position='end' to append at the bottom, or position='after:## Section Name'
    to insert after a specific heading. The text is inserted before the next
    same-or-higher-level heading.
    """
    async with _get_session_and_user() as (session, user):
        return await _append_wiki(session, user, project_key, slug, text, position)


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_read_wiki_section"],
    summary=(
        "Read one section of a wiki page by heading ('## Name' exact, or 'Name' at any level). Saves tokens on long "
        "pages."
    ),
    params={
        "heading": "'## Architecture' or 'Architecture'.",
        "include_children": "Include sub-headings (default true).",
    },
)
async def specivo_read_wiki_section(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    heading: Annotated[
        str,
        Field(description="Section heading, e.g. '## Architecture' or just 'Architecture'."),
    ],
    include_children: Annotated[
        bool,
        Field(description="If true (default), include sub-headings. If false, stop at the first sub-heading."),
    ] = True,
) -> str:
    """Read a single section from a wiki page by heading. Saves tokens on large pages.

    Accepts both '## Foo' (exact heading) and 'Foo' (searches all levels).
    Use specivo_read_wiki(metadata_only=true) first to check the page exists,
    then read specific sections.
    """
    async with _get_session_and_user() as (session, user):
        return await _read_wiki_section(
            session,
            user,
            project_key,
            slug,
            heading,
            include_children,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_replace_wiki_section"],
    summary=(
        "Replace a wiki section's body up to the next same-or-higher heading; the heading line stays. Read it first "
        "with specivo_read_wiki_section."
    ),
    params={
        "heading": "'## Architecture' or 'Architecture'.",
        "text": "New section body (Markdown).",
    },
)
async def specivo_replace_wiki_section(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    heading: Annotated[
        str,
        Field(description="Section heading to replace, e.g. '## Architecture' or just 'Architecture'."),
    ],
    text: Annotated[str, Field(description="New section body (the heading line is preserved).")],
) -> str:
    """Replace a section's body in a wiki page while preserving the heading line.

    Replaces everything between the heading and the next same-or-higher-level heading.
    Use specivo_read_wiki_section first to see the current content.
    """
    async with _get_session_and_user() as (session, user):
        return await _replace_wiki_section(session, user, project_key, slug, heading, text)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_create_wiki"],
    summary=(
        "Create a wiki page; the slug is derived from the title. parent_slug nests it; tags tags it in the same call "
        "(never write tags into the text)."
    ),
    params={
        "tags": "Tag names; existing names reused, new ones created.",
        "title": "Page title (the slug derives from it).",
    },
)
async def specivo_create_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    title: Annotated[str, Field(description="Page title. Slug is auto-derived from this.")],
    text: Annotated[str, Field(description="Page content (Markdown).")],
    parent_slug: Annotated[str | None, Field(description="Parent page slug for nested hierarchy.")] = None,
    tags: Annotated[
        list[str] | None,
        Field(
            description=(
                "Tag names to apply at creation, e.g. ['backend', 'needs-review'] "
                "(same rules as specivo_tag op='add': existing names are reused "
                "case-insensitively, missing ones are created; at most 100 names "
                "of up to 64 characters). Check specivo_list_tags first."
            )
        ),
    ] = None,
) -> str:
    """Create a new wiki page. Slug is auto-derived from the title.

    Use parent_slug to nest under an existing page.
    Pass tags to tag the page in the same call; invalid names return an
    error and nothing is created. Never write tags into the text.
    Link pages with ``[[Page title]]`` (this project's wiki) or
    ``[[KEY:Page title]]`` / ``[[KEY:Page title|label]]`` (project KEY's wiki).
    """
    async with _get_session_and_user() as (session, user):
        return await _create_wiki(session, user, project_key, title, text, parent_slug, tags)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_update_wiki_metadata"],
    summary=(
        "Change a wiki page's title (old slug redirects), parent (parent_slug, '' = root) or protected flag without "
        "touching its content. Pass at least one."
    ),
    params={
        "parent_slug": "New parent slug; '' = root level.",
        "title": "New title (renames; the old slug redirects).",
        "protected": "Protected flag.",
    },
)
async def specivo_update_wiki_metadata(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug to update.")],
    parent_slug: Annotated[
        str | None,
        Field(description="New parent page slug. Empty string '' to make root-level. None to leave unchanged."),
    ] = None,
    title: Annotated[
        str | None,
        Field(description="New title. Renames the page and creates a redirect from the old slug."),
    ] = None,
    protected: Annotated[
        bool | None,
        Field(description="Set protected flag. None to leave unchanged."),
    ] = None,
) -> str:
    """Update wiki page metadata (parent, title, protected flag) without editing content.

    At least one of parent_slug, title, or protected must be provided.
    For title changes, a redirect from the old slug is created automatically.
    Set parent_slug to empty string '' to make the page root-level.
    """
    async with _get_session_and_user() as (session, user):
        return await _update_wiki_metadata(session, user, project_key, slug, parent_slug, title, protected)


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_delete_wiki"],
    summary=(
        "Destructive: move a wiki page to the trash (restore with specivo_restore_wiki). Children are re-parented "
        "unless cascade_children=true. The Home page cannot be deleted."
    ),
    params={
        "cascade_children": "true also deletes child pages; false re-parents them.",
    },
)
async def specivo_delete_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug to delete.")],
    cascade_children: Annotated[
        bool, Field(description="If true, also delete all child pages. If false, re-parent children.")
    ] = False,
) -> str:
    """Soft-delete a wiki page (moves to trash).

    The Home page cannot be deleted. If cascade_children is true, all
    descendant pages are also deleted. Otherwise children are re-parented.
    Deleted pages can be restored with specivo_restore_wiki.
    """
    async with _get_session_and_user() as (session, user):
        return await _delete_wiki(session, user, project_key, slug, cascade_children)


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_restore_wiki"],
    summary="Restore a deleted wiki page from the trash; fails if an active page has the same slug.",
)
async def specivo_restore_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Slug of the deleted wiki page to restore.")],
    cascade: Annotated[bool, Field(description="If true (default), also restore co-deleted child pages.")] = True,
) -> str:
    """Restore a soft-deleted wiki page from trash.

    Fails if an active page with the same slug already exists.
    Use specivo_list_wiki_pages to check before restoring.
    """
    async with _get_session_and_user() as (session, user):
        return await _restore_wiki(session, user, project_key, slug, cascade)
