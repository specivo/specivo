"""The project an audit row about two linked items is filed under.

A row of the link family names both ends by ref: typed links added or
removed (``ref``, ``other_ref``), link suggestion decisions, and the MCP
path read (``get_links`` with ``to``). Filed under one end's project, it
would show the other end's ref to that project's audit readers (its agent
session steps, ``project_rows_clause``), who may not read the other
project. So such a row is filed under a project only when both ends are in
it; otherwise it names no project and only instance-wide audit readers see
it (the admin audit log), as other cross-project rows. A project-less row
reaches a project's readers only for the tools of ``PROJECT_FREE_TOOLS``,
none of which is a link tool.

Rows that name one item stay in its project: a ``get_links`` graph read
(its root), tag rows (the tag's own project), and link review rows, which
name the edge by id only.
"""

from __future__ import annotations


def shared_project(*project_ids: int | None) -> int | None:
    """The one project every end is in; None when they differ or one end's project is unknown."""
    ids = set(project_ids)
    if len(ids) != 1 or None in ids:
        return None
    return ids.pop()
