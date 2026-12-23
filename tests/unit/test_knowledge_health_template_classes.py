"""The knowledge health page's stylesheet is bundled and its documentation link form keeps a full-size button.

The page, its settings form, the review banner and the issue documentation hint once used utility
classes from another framework that Specivo does not ship, so their spacing silently fell away and
the settings fields went out of line. That every class they use is defined is now checked for all
templates by ``test_css_classes_defined.py``.
"""

from __future__ import annotations

import pytest

from tests.unit.test_css_classes_defined import CSS_ENTRY, ROOT, _bundled_files

pytestmark = pytest.mark.unit

THEME = ROOT / "specivo/templates/themes/default"


def test_the_knowledge_health_stylesheet_is_bundled() -> None:
    stylesheet = (CSS_ENTRY.parent / "pages/knowledge-health.css").resolve()
    assert stylesheet in _bundled_files(CSS_ENTRY.resolve())


def test_the_documentation_link_form_uses_a_full_size_button() -> None:
    # A small button beside a field is the mismatch the form style guide rules out.
    assert "sp-btn-sm" not in (THEME / "components/documentation_link.html").read_text()
