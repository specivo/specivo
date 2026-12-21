"""Every class the knowledge health templates use is defined in the frontend CSS.

The page, its settings form, the review banner and the issue documentation hint once used utility
classes from another framework (``mb-2``, ``d-flex``, ``gap-2``) that Specivo does not ship, so their
spacing silently fell away and the settings fields went out of line.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
THEME = ROOT / "specivo/templates/themes/default"
TEMPLATES = (
    "pages/knowledge/health.html",
    "pages/knowledge/_health_results.html",
    "pages/knowledge/_health_actions.html",
    "pages/knowledge/_health_settings.html",
    "pages/knowledge/_stale_banner.html",
    "pages/issues/_docs_link_hint.html",
    "components/documentation_link.html",
)
_CLASS_ATTR = re.compile(r'\bclass="([^"]*)"')
_TEMPLATE_CODE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}")


def _css_classes() -> set[str]:
    text = "\n".join(path.read_text() for path in (ROOT / "frontend/css").rglob("*.css"))
    return set(re.findall(r"\.([A-Za-z_][\w-]*)", text))


def _template_classes(name: str) -> set[str]:
    found: set[str] = set()
    for value in _CLASS_ATTR.findall((THEME / name).read_text()):
        found.update(_TEMPLATE_CODE.sub(" ", value).split())
    return found


@pytest.mark.parametrize("name", TEMPLATES)
def test_every_class_is_defined_in_the_css(name: str) -> None:
    missing = sorted(_template_classes(name) - _css_classes())
    assert not missing, f"{name} uses classes no stylesheet defines: {missing}"


def test_the_documentation_link_form_uses_a_full_size_button() -> None:
    # A small button beside a field is the mismatch the form style guide rules out.
    assert "sp-btn-sm" not in (THEME / "components/documentation_link.html").read_text()
