"""The drill-down state of the AI spend report pages: the URL form, the drill order and the colour slots."""

from __future__ import annotations

import pytest

from specivo.services.ai_usage_chart_service import NEUTRAL_SLOT, NO_PROJECT, OTHER, color_slots
from specivo.web.pages.ai_spend_reports.form import SESSIONS, ReportForm, next_group

pytestmark = pytest.mark.unit


def test_next_group_follows_the_drill_order() -> None:
    assert next_group("project", {"project"}, instance=True) == "user"
    assert next_group("user", {"project", "user"}, instance=True) == "issue"
    assert next_group("issue", {"issue"}, instance=True) == SESSIONS
    assert next_group("tool", {"tool"}, instance=True) == "user"
    assert next_group("tool", {"tool", "user"}, instance=True) == "issue"
    assert next_group("model", {"model", "user", "issue"}, instance=True) == SESSIONS
    assert next_group("provider", {"provider"}, instance=False) == "model"


def test_form_reads_the_drill_state_and_drops_junk() -> None:
    form = ReportForm.read(group="sessions", group2="user", project="rda", issue="rda-1", page="2", per_page="7")
    assert form.sessions and form.group2 == "" and form.group_by == ["model"]
    assert form.project == "RDA" and form.issue == "RDA-1"
    assert form.page == 2 and form.per_page == 25  # 7 is not a page size
    assert form.paging.offset == 25
    assert ReportForm.read(group="salary").group == "user"
    assert ReportForm.read(page="-3").page == 1
    # No grouping asked for: the scope decides.
    assert ReportForm.read(group=None).for_scope(instance=True).group == "project"
    assert ReportForm.read(group=None).for_scope(instance=False).group == "user"
    # A project report never takes a project filter.
    assert ReportForm.read(project="RDB").for_scope(instance=False).project == ""
    # The page only travels with the sessions level.
    assert "page" not in ReportForm.read(group="user", page="2").query()
    assert "page=2" in ReportForm.read(group="sessions", page="2").query()


def test_color_slots_rank_and_keep_grey_for_the_rest() -> None:
    keys = ["a", "b", NO_PROJECT, "c", "d", "e", "f", "g", "h", OTHER]
    slots = color_slots(keys)
    assert [slots[k] for k in ("a", "b", "c", "d", "e", "f", "g")] == [0, 1, 2, 3, 4, 5, 6]
    assert slots["h"] == slots[OTHER] == slots[NO_PROJECT] == NEUTRAL_SLOT


def test_release_and_sprint_in_the_drill_state() -> None:
    from urllib.parse import parse_qs

    from specivo.web.pages.ai_spend_reports.drill import _tabs
    from specivo.web.pages.ai_spend_reports.form import DRILL_ORDER

    form = ReportForm.read(group="user", version="12", sprint="-")
    assert (form.version, form.sprint) == ("12", "-")
    assert form.filtered() == ["version", "sprint"]
    assert DRILL_ORDER.index("project") < DRILL_ORDER.index("version") < DRILL_ORDER.index("user")
    query = parse_qs(form.query())
    assert query["version"] == ["12"] and query["sprint"] == ["-"]
    # Anything but an id or "-" is no filter.
    assert ReportForm.read(version="1.0", sprint="12abc").version == ""
    assert ReportForm.read(sprint="12abc").sprint == ""
    assert next_group("version", {"version"}, instance=False) == "user"
    assert next_group("sprint", {"sprint", "user"}, instance=False) == "issue"
    # Release and sprint buttons within one project only.
    groups = lambda tabs: [t["group"] for t in tabs]  # noqa: E731
    assert "version" in groups(_tabs("/r/", ReportForm.read(group="user"), instance=False))
    assert "version" not in groups(_tabs("/r/", ReportForm.read(group="project"), instance=True))
    assert "sprint" in groups(_tabs("/r/", ReportForm.read(group="user", project="RDA"), instance=True))
    assert "sprint" not in groups(_tabs("/r/", ReportForm.read(group="user", project="-"), instance=True))
    tabs = {t["group"]: t for t in _tabs("/r/", form, instance=False)}
    assert tabs["version"]["disabled"] and tabs["sprint"]["disabled"]
