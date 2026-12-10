"""Reading an issue's relation history through the issue API, and the relation types from each side."""

from __future__ import annotations

from httpx import AsyncClient

from specivo.models.issue import Issue

#: The type given on the first issue, and what the second issue's history must say.
SIDES = [
    ("follows", "precedes"),
    ("blocked", "blocks"),
    ("duplicated", "duplicates"),
    ("copied_from", "copied_to"),
    ("precedes", "follows"),
    ("blocks", "blocked"),
    ("duplicates", "duplicated"),
    ("copied_to", "copied_from"),
    ("relates", "relates"),
]

#: The types stored the other way round (from/to swapped on create).
REVERSED = frozenset({"follows", "blocked", "duplicated", "copied_from"})


async def relation_history(client: AsyncClient, item: Issue) -> list[tuple[str, str | None, str | None]]:
    """The relation entries of *item*'s history, read through the issue API: (type, added, removed)."""
    resp = await client.get(f"/api/v1/issues/{item.display_key}/", params={"include": "journals"})
    assert resp.status_code == 200, resp.text
    return [
        (detail["prop_key"], detail["new_value"], detail["old_value"])
        for journal in resp.json()["journals"]
        for detail in journal["details"]
        if detail["property"] == "relation"
    ]
