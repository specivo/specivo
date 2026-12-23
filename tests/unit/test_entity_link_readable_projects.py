"""The project rule of the link graph's decision reads, as SQL (``entity_link_decisions.ReadableProjects``)."""

from __future__ import annotations

import pytest
from sqlalchemy import column
from sqlalchemy.dialects import postgresql

from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.entity_link_decisions import ReadableProjects
from specivo.services.permission_service import Permission


def _sql(projects: ReadableProjects) -> str:
    clause = projects.clause(column("project_id"))
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_an_administrators_rule_is_the_module_gate_alone() -> None:
    gate = ReadableProjects.gated(Permission.VIEW_ISSUES, Permission.VIEW_WIKI)
    assert gate.modules == ("issue_tracking", "wiki")
    sql = _sql(gate)
    assert "enabled_modules" in sql
    assert "'issue_tracking'" in sql and "'wiki'" in sql
    assert gate.empty is False


def test_a_key_limit_narrows_the_gate() -> None:
    gate = ReadableProjects.gated(Permission.VIEW_WIKI)
    with bound_scope(ProjectScope(frozenset({7, 3}))):
        sql = _sql(gate)
        assert gate.empty is False
    assert "project_id IN (3, 7)" in sql
    assert "enabled_modules" in sql


def test_a_key_limited_to_nothing_is_empty() -> None:
    gate = ReadableProjects.gated(Permission.VIEW_WIKI)
    with bound_scope(ProjectScope(frozenset())):
        assert gate.empty is True
        assert "false" in _sql(gate)


def test_an_id_set_is_bound_as_one_array_and_none_is_false() -> None:
    assert "enabled_modules" not in _sql(ReadableProjects(frozenset({4})))
    assert ReadableProjects(frozenset()).empty is True
    assert _sql(ReadableProjects(frozenset())) == "false"


def test_a_permission_without_a_module_is_refused() -> None:
    with pytest.raises(ValueError, match="no project module"):
        ReadableProjects.gated(Permission.VIEW_ISSUES, Permission.MANAGE_PROJECT)
