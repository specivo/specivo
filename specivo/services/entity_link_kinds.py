"""The edge kinds of the link graph read from the items' own tables and from ``entity_links``.

Text kinds are stored (``entity_links``); structured kinds are read live from
their own tables. The hub kinds live with the hubs (``entity_link_nodes``),
the decision and meeting kinds with their readers.
"""

from __future__ import annotations

from collections.abc import Iterable

from specivo.models.entity_link import KIND_ATTACHMENT_LINK, KIND_MENTION, KIND_TYPED_LINK, KIND_WIKI_LINK

KIND_RELATION = "relation"
KIND_PARENT = "parent"
KIND_CHILD = "child"
KIND_ATTACHMENT = "attachment"
KIND_COMMIT = "commit"
KIND_PULL_REQUEST = "pull_request"
# A suggested link between two similar items (``link_suggestion_service``): never read unless asked for.
KIND_SIMILAR = "similar"
TEXT_LINK_KINDS = frozenset({KIND_WIKI_LINK, KIND_MENTION, KIND_ATTACHMENT_LINK})
# Kinds stored in ``entity_links``: the text links, and the typed links made by accepting a suggestion.
STORED_LINK_KINDS = TEXT_LINK_KINDS | {KIND_TYPED_LINK}
STRUCTURED_KINDS = frozenset({KIND_RELATION, KIND_PARENT, KIND_CHILD, KIND_ATTACHMENT, KIND_COMMIT, KIND_PULL_REQUEST})


def with_suggestions(
    named: Iterable[str] | None, defaults: frozenset[str], include: bool
) -> tuple[list[str] | None, frozenset[str]]:
    """The kinds a caller *named*, if any, and the *defaults*; with *include*, suggestions join whichever is read.

    Only a named kind expands a hub or a chat, so asking for suggestions names none.
    """
    kinds = list(named) if named else None
    if not include:
        return kinds, defaults
    if kinds is None:
        return None, defaults | {KIND_SIMILAR}
    return sorted({*kinds, KIND_SIMILAR}), defaults
