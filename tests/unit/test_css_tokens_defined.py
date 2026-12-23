"""Every ``var(--sp-...)`` the UI uses is defined.

A custom property that is never declared makes the declaration that uses it invalid at
computed-value time, so the background, colour or shadow silently falls back to its
initial value (a chip with no fill, a hover with no change). The fallback inside
``var(--x, fallback)`` hides that just as well, so a fallback does not count as a
definition either.

A name is defined when tokens.css declares it, or when a stylesheet under frontend/css
declares it as a scoped variable (a component setting ``--sp-notif-color`` per kind,
for instance). The few that are set at run time, by a template's ``style`` attribute or
by JavaScript, are listed in RUNTIME with where they are set; the test checks that
they still are.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = ROOT / "frontend" / "css"
JS_DIR = ROOT / "frontend" / "js"
TEMPLATES = ROOT / "specivo" / "templates"

# Set at run time: name -> where it is set (a path under the repository root).
RUNTIME: dict[str, str] = {
    "sp-cal-slots": "specivo/templates/themes/default/pages/calendar/_week.html",
    "sp-cal-row": "specivo/templates/themes/default/pages/calendar/_week.html",
    "sp-cal-rows": "specivo/templates/themes/default/pages/calendar/_week.html",
    "sp-cal-lanes": "specivo/templates/themes/default/pages/calendar/_week.html",
    "sp-player-h": "frontend/js/modules/transcript-player.js",
    "sp-select-bar-h": "frontend/js/modules/transcript-select.js",
}

_DECL = re.compile(r"--(sp-[\w-]+)\s*:")
# A literal name only: ``var(--sp-status-{{ name }}, ...)`` in a template is built at render time.
_USE = re.compile(r"var\(\s*--(sp-[\w-]+)\s*[,)]")


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _defined() -> set[str]:
    names: set[str] = set()
    for path in CSS_DIR.rglob("*.css"):
        names |= set(_DECL.findall(_strip_comments(path.read_text(encoding="utf-8"))))
    return names


DEFINED = _defined()
_SOURCES = [
    *sorted(CSS_DIR.rglob("*.css")),
    *sorted(TEMPLATES.rglob("*.html")),
    *sorted(JS_DIR.rglob("*.js")),
]


@pytest.mark.parametrize("path", _SOURCES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_used_custom_property_is_defined(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".css":
        text = _strip_comments(text)
    missing = sorted({name for name in _USE.findall(text) if name not in DEFINED and name not in RUNTIME})
    assert not missing, f"{path.relative_to(ROOT)} uses undefined custom properties: " + ", ".join(
        f"--{name}" for name in missing
    )


@pytest.mark.parametrize(("name", "where"), sorted(RUNTIME.items()))
def test_runtime_custom_properties_are_still_set_where_listed(name: str, where: str) -> None:
    assert name not in DEFINED, f"--{name} is declared in CSS now: drop it from RUNTIME"
    assert re.search(rf"--{re.escape(name)}(?![-\w])", (ROOT / where).read_text(encoding="utf-8")), (
        f"--{name} is no longer set in {where}"
    )


def test_the_check_sees_an_undefined_name() -> None:
    assert _USE.findall("a { color: var(--sp-nope, red); b: var(--sp-x) }") == ["sp-nope", "sp-x"]
    assert "sp-text-primary" in DEFINED
    assert "sp-bg-muted" not in DEFINED
