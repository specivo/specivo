"""Every class the knowledge health templates use is defined in the CSS the app bundles.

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
CSS = ROOT / "frontend/css"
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
# A plain class attribute; not Alpine's :class or x-bind:class, whose value is an expression.
_CLASS_ATTR = re.compile(r"""(?<![:\w-])class=(["'])(.*?)\1""")
_TEMPLATE_CODE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}")
_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_IMPORT = re.compile(r"""@import\s+["']([^"']+)["']""")


def _bundled_files(entry: Path, seen: set[Path] | None = None) -> set[Path]:
    """The stylesheet *entry* and every file its ``@import`` chain reaches."""
    seen = set() if seen is None else seen
    if entry in seen:
        return seen
    seen.add(entry)
    for target in _IMPORT.findall(_COMMENT.sub("", entry.read_text())):
        _bundled_files((entry.parent / target).resolve(), seen)
    return seen


def _css_classes() -> set[str]:
    """Class names in the selectors of the bundled stylesheets (comments and declarations left out)."""
    found: set[str] = set()
    for path in _bundled_files((CSS / "specivo.css").resolve()):
        text = _COMMENT.sub("", path.read_text())
        for selector in re.findall(r"([^{}]+)\{", text):
            found.update(re.findall(r"\.([A-Za-z_][\w-]*)", selector))
    return found


def _template_classes(name: str) -> set[str]:
    found: set[str] = set()
    for _, value in _CLASS_ATTR.findall((THEME / name).read_text()):
        found.update(_TEMPLATE_CODE.sub(" ", value).split())
    return found


@pytest.mark.parametrize("name", TEMPLATES)
def test_every_class_is_defined_in_the_bundled_css(name: str) -> None:
    missing = sorted(_template_classes(name) - _css_classes())
    assert not missing, f"{name} uses classes no bundled stylesheet defines: {missing}"


def test_the_knowledge_health_stylesheet_is_bundled() -> None:
    assert (CSS / "pages/knowledge-health.css").resolve() in _bundled_files((CSS / "specivo.css").resolve())


def test_the_documentation_link_form_uses_a_full_size_button() -> None:
    # A small button beside a field is the mismatch the form style guide rules out.
    assert "sp-btn-sm" not in (THEME / "components/documentation_link.html").read_text()
