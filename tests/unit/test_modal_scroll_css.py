"""The shared dialog CSS keeps long dialogs scrollable on short screens.

``.sp-modal`` caps its height at the viewport. Its body must take the remaining height and
scroll, also when a ``<form>`` wraps body and footer (the project dialogs do), or the footer
with the submit button is cut off. The E2E check is ``tests/e2e/test_modal_short_viewport.py``;
this test guards the rules themselves so a later stylesheet cannot quietly undo them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

CSS_DIR = Path(__file__).resolve().parents[2] / "frontend" / "css"
BASE_CSS = CSS_DIR / "base.css"

_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _declarations(css: str, selector: str) -> dict[str, str]:
    """Merged declarations of every top-level rule whose selector list contains ``selector``."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css)
    merged: dict[str, str] = {}
    for selectors, body in _RULE.findall(css):
        if selector not in (s.strip() for s in selectors.split(",")):
            continue
        for decl in body.split(";"):
            if ":" in decl:
                prop, value = decl.split(":", 1)
                merged[prop.strip()] = value.strip()
    return merged


def test_modal_caps_its_height_and_can_scroll() -> None:
    modal = _declarations(BASE_CSS.read_text(), ".sp-modal")
    assert modal["display"] == "flex" and modal["flex-direction"] == "column"
    assert modal["max-height"].endswith("dvh")
    assert modal["overflow-y"] == "auto"


def test_form_inside_a_modal_joins_the_flex_column() -> None:
    form = _declarations(BASE_CSS.read_text(), ".sp-modal > form")
    assert form["display"] == "flex" and form["flex-direction"] == "column"
    assert form["min-height"] == "0"


def test_modal_body_scrolls_and_header_footer_keep_their_height() -> None:
    css = BASE_CSS.read_text()
    body = _declarations(css, ".sp-modal-body")
    assert body["overflow-y"] == "auto" and body["min-height"] == "0"
    assert _declarations(css, ".sp-modal-header")["flex-shrink"] == "0"
    assert _declarations(css, ".sp-modal-footer")["flex-shrink"] == "0"


@pytest.mark.parametrize("path", sorted(CSS_DIR.rglob("*.css")), ids=lambda p: str(p.relative_to(CSS_DIR)))
def test_no_stylesheet_takes_the_scrolling_away(path: Path) -> None:
    css = path.read_text()
    for selector in (".sp-modal", ".sp-modal > form", ".sp-modal-body"):
        decls = _declarations(css, selector)
        for prop in ("overflow", "overflow-y"):
            assert decls.get(prop, "auto") in ("auto", "scroll"), f"{path.name}: {selector} {prop}"
        if path != BASE_CSS and selector != ".sp-modal":
            # The flex sizing that lets the body shrink lives in base.css only.
            for prop in ("display", "flex", "flex-shrink", "min-height", "max-height"):
                assert prop not in decls, f"{path.name}: {selector} sets {prop}"
