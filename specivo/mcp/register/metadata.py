"""Issue and wiki metadata values and the metadata schemas that validate them."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.metadata import (
    _create_metadata_schema,
    _delete_metadata_schema,
    _list_metadata_schemas,
    _metadata,
    _update_metadata_schema,
)
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_metadata_schemas"],
    summary=(
        "List a project's metadata schemas: the custom keys issues and pages may carry, with types and allowed values. "
        "Call before setting metadata."
    ),
    params={
        "content_type": "Only this content type, e.g. 'issue'.",
    },
)
async def specivo_list_metadata_schemas(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    tracker_id: Annotated[int | None, Field(description="Filter to schemas for this tracker ID.")] = None,
    content_type: Annotated[
        str | None,
        Field(description="Filter to a single content type (e.g. 'issue'). None = all types."),
    ] = None,
) -> str:
    """Discover custom metadata schemas for a project.

    Call this before creating or updating issues to learn what metadata
    fields are available. When tracker_id is given, returns schemas
    applicable to that specific tracker. When content_type is given,
    returns only schemas targeting that content kind.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_metadata_schemas(session, user, project_key, tracker_id, content_type)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_create_metadata_schema"],
    summary=(
        "Create a metadata schema (JSON Schema Draft 2020-12) for a project. Needs manage_project; audited. Check "
        "specivo_list_metadata_schemas for existing names first."
    ),
    params={
        "name": "Schema name, unique per project, tracker and content type.",
        "schema": "JSON Schema body (Draft 2020-12).",
        "tracker_id": "Only this tracker (from specivo_list_lookups); omit for all.",
    },
)
async def specivo_create_metadata_schema(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Human-readable schema name, unique per (project, tracker, content_type).")],
    schema: Annotated[
        dict,
        Field(description="Full JSON Schema body (the schema_definition). Must be a valid Draft 2020-12 schema."),
    ],
    content_type: Annotated[
        str,
        Field(description="Entity type the schema applies to. Defaults to 'issue'."),
    ] = "issue",
    tracker_id: Annotated[
        int | None,
        Field(description="Restrict schema to a single tracker ID. None = applies to all trackers in the project."),
    ] = None,
    description: Annotated[
        str | None,
        Field(description="Optional human description shown in admin UI."),
    ] = None,
) -> str:
    """Create a metadata schema for a project.

    Requires the 'manage_project' permission on the target project.
    The mutation is recorded in the security audit log
    (METADATA_SCHEMA_CREATED event).

    Use specivo_list_metadata_schemas first to see existing schemas
    and avoid duplicate names.
    """
    async with _get_session_and_user() as (session, user):
        return await _create_metadata_schema(
            session,
            user,
            project_key,
            name,
            schema,
            content_type=content_type,
            tracker_id=tracker_id,
            description=description,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_update_metadata_schema"],
    summary=(
        "Patch a metadata schema (schema_id from specivo_list_metadata_schemas); omitted fields stay. Needs "
        "manage_project; audited."
    ),
    params={
        "tracker_id": "New tracker id; null = all trackers.",
    },
)
async def specivo_update_metadata_schema(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    schema_id: Annotated[int, Field(description="Numeric schema ID from specivo_list_metadata_schemas.")],
    name: Annotated[str | None, Field(description="New name. Omit to keep current.")] = None,
    tracker_id: Annotated[
        int | None,
        Field(description="New tracker_id. Omit to keep current. Pass null to clear (project-wide)."),
    ] = None,
    schema: Annotated[
        dict | None,
        Field(description="Replacement JSON Schema body. Omit to keep current."),
    ] = None,
    description: Annotated[
        str | None,
        Field(description="New description. Omit to keep current."),
    ] = None,
) -> str:
    """Patch a metadata schema.

    Requires the 'manage_project' permission on the target project.
    The mutation is recorded in the security audit log
    (METADATA_SCHEMA_UPDATED event).

    Only provided fields are applied; omitted fields are left unchanged.
    """
    async with _get_session_and_user() as (session, user):
        return await _update_metadata_schema(
            session,
            user,
            project_key,
            schema_id,
            name=name,
            tracker_id=tracker_id,
            schema=schema,
            description=description,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_delete_metadata_schema"],
    summary=(
        "Destructive: delete a metadata schema. Refused while issues still hold values for its keys. Needs "
        "manage_project; audited."
    ),
)
async def specivo_delete_metadata_schema(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    schema_id: Annotated[int, Field(description="Numeric schema ID from specivo_list_metadata_schemas.")],
) -> str:
    """Delete a metadata schema.

    Requires the 'manage_project' permission on the target project.
    The mutation is recorded in the security audit log
    (METADATA_SCHEMA_DELETED event).

    Fails with a conflict error if any issue still has metadata
    matching the schema's defined keys (safe-delete behaviour).
    """
    async with _get_session_and_user() as (session, user):
        return await _delete_metadata_schema(session, user, project_key, schema_id)


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_metadata"],
    summary=(
        "Get, set, delete, append to or remove from one metadata key on an issue or wiki page ('issue:ACME-12', "
        "'wiki:ACME/slug'). Values are checked against the schemas (specivo_list_metadata_schemas). get needs "
        "view_issues, the rest edit_issues."
    ),
    params={
        "target_ref": "'issue:ACME-12' (or 'ACME-12') or 'wiki:ACME/slug'.",
        "key": "Metadata key.",
        "op": "",
        "value": "set: any JSON; append/remove: a value or list.",
    },
)
async def specivo_metadata(
    target_ref: Annotated[
        str,
        Field(
            description=(
                "Scheme-prefixed entity reference, e.g. 'issue:ACME-12'. "
                "Bare issue refs like 'ACME-12' are accepted for backward compatibility."
            ),
        ),
    ],
    key: Annotated[str, Field(description="Metadata key to mutate.")],
    op: Annotated[
        Literal["set", "get", "delete", "append", "remove"],
        Field(description="One of: set, get, delete, append, remove."),
    ],
    value: Annotated[
        Any,
        Field(
            default=None,
            description=(
                "Value to apply. For 'set', any JSON value. "
                "For 'append'/'remove', a scalar or list. Ignored for 'get' and 'delete'."
            ),
        ),
    ] = None,
) -> str:
    """Read or mutate a single metadata key on an entity.

    Supported operations:
    - set: metadata[key] = value (any JSON value)
    - get: return metadata[key] as JSON inside a content block, or '(not set)' if missing
    - delete: remove key (silent no-op if missing)
    - append: append to a list at key (missing key -> new list)
    - remove: drop matching items from a list at key

    The 'get' op is read-only and requires only view_issues permission;
    all other ops require edit_issues. Use specivo_list_metadata_schemas
    first to discover available fields. A refused call returns an error
    and writes nothing.

    The new value of the key is checked against the issue's schemas; one
    that does not match (wrong type, a choice not listed, a list item that
    breaks the pattern, a key the schema does not allow) returns an error
    naming the key, and nothing is written. Only the key you change is
    checked, so old values under other keys never block the call.
    """
    async with _get_session_and_user() as (session, user):
        return await _metadata(session, user, target_ref, key, op, value)
