"""The SQL module gate of search: aliases only, module names bound, catalogue modules only."""

from __future__ import annotations

import pytest

from specivo.services.permission_service import Permission
from specivo.services.search_module_gate import WIKI_GATE, ModuleGate

pytestmark = pytest.mark.unit


def test_the_wiki_gate_follows_the_catalogue():
    assert WIKI_GATE == ModuleGate("wiki")
    assert ModuleGate.for_permission(Permission.VIEW_WIKI) == WIKI_GATE


def test_the_predicate_binds_the_projects_and_names_only_the_column():
    assert WIKI_GATE.sql("w.project_id") == "w.project_id = ANY(:gate_wiki_project_ids)"
    assert WIKI_GATE.param == "gate_wiki_project_ids"


def test_a_second_module_gets_its_own_parameter():
    meetings = ModuleGate("meetings")
    assert meetings.param != WIKI_GATE.param
    assert meetings.sql("mt.project_id") == "mt.project_id = ANY(:gate_meetings_project_ids)"


@pytest.mark.parametrize(
    "column", ["w.project_id OR 1=1", "w.project_id; --", "W.Project_Id", "", "a.b.c", "1", "w.project_id\n"]
)
def test_anything_but_a_column_reference_is_refused(column):
    with pytest.raises(ValueError, match="Not a column reference"):
        WIKI_GATE.sql(column)


def test_unknown_modules_and_ungated_permissions_are_refused():
    with pytest.raises(ValueError, match="Unknown project module"):
        ModuleGate("wikki")
    with pytest.raises(ValueError, match="depends on no project module"):
        ModuleGate.for_permission(Permission.MANAGE_PROJECT)
