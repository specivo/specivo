"""Issue relations: list, add and remove."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.relations import _add_relation, _list_relations, _remove_relation
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_list_relations"],
    summary="List an issue's relations with relation IDs (for specivo_remove_relation).",
)
async def specivo_list_relations(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
) -> str:
    """List all relations for an issue.

    Returns relation ID, type, and target issue key.
    Use the relation ID with specivo_remove_relation.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_relations(session, user, issue_ref)


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_add_relation"],
    summary=(
        "Relate two issues: 'issue_ref <relation_type> issue_to_key', e.g. ACME-1 blocks ACME-2. delay (days) only for "
        "precedes/follows."
    ),
    params={
        "issue_ref": "Source issue key, e.g. ACME-12.",
        "relation_type": "",
    },
)
async def specivo_add_relation(
    issue_ref: Annotated[str, Field(description="Source issue display key, e.g. ACME-12.")],
    issue_to_key: Annotated[str, Field(description="Target issue display key, e.g. ACME-15.")],
    relation_type: Annotated[
        Literal[
            "relates",
            "blocks",
            "blocked",
            "duplicates",
            "duplicated",
            "precedes",
            "follows",
            "copied_to",
            "copied_from",
        ],
        Field(description="relates|blocks|blocked|duplicates|duplicated|precedes|follows|copied_to|copied_from."),
    ],
    delay: Annotated[int | None, Field(description="Delay in days. Only meaningful for precedes/follows.")] = None,
) -> str:
    """Create a relation between two issues.

    Relation types: relates, blocks, blocked, duplicates, duplicated,
    precedes, follows, copied_to, copied_from.
    """
    async with _get_session_and_user() as (session, user):
        return await _add_relation(session, user, issue_ref, issue_to_key, relation_type, delay)


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_remove_relation"],
    summary="Remove a relation by ID (from specivo_list_relations) attached to issue_ref.",
)
async def specivo_remove_relation(
    issue_ref: Annotated[str, Field(description="Issue display key, e.g. ACME-12.")],
    relation_id: Annotated[int, Field(description="Relation ID from specivo_list_relations.")],
) -> str:
    """Remove a relation by its ID.

    Use specivo_list_relations first to find the relation ID. The relation must
    be attached to issue_ref, and both of its issues must be visible to you.
    """
    async with _get_session_and_user() as (session, user):
        return await _remove_relation(session, user, issue_ref, relation_id)
