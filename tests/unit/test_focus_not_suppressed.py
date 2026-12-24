"""No control loses its focus ring without a visible replacement (WCAG 2.4.7, 2.4.11).

base.css draws one ring for everything (``:where(:focus-visible)``, zero specificity), so a
component rule that says ``outline: none`` or ``outline: 0`` silently takes it away. That is
allowed only when the same stylesheet puts something visible back for the same selector:

- a ``:focus``, ``:focus-visible`` or ``:focus-within`` rule on that selector that draws an
  outline, a box-shadow or a border colour, or
- a ``:focus-within`` or ``:has(...:focus-visible)`` rule on an ancestor written at the start of
  the selector (``.sp-scope-select:has(select:focus-visible)`` for ``.sp-scope-select select``), or
- the suppressing rule is itself a focus rule and draws a box-shadow or a border colour.

Elements that take focus only from script (``tabindex="-1"`` headings and regions the page
moves focus to) and rows whose ring comes from an ancestor the selector does not name are
listed in EXEMPT, with the reason; the test checks that each listed rule still exists.

Inline ``style`` attributes in templates cannot carry a focus rule at all, so ``outline: none``
is not allowed there.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = ROOT / "frontend" / "css"
TEMPLATES = ROOT / "specivo" / "templates"

# (stylesheet under frontend/css, selector) -> why it may drop the ring.
EXEMPT: dict[tuple[str, str], str] = {
    ("kanban.css", ".sp-live-board-content:focus"): "tabindex=-1 region; focus moves there after a live refresh",
    ("pages/issue-detail.css", "#issue-activity:focus"): "tabindex=-1 region; focus moves there after a live refresh",
    ("pages/issue-detail.css", ".sp-live-banner-gone:focus"): "tabindex=-1 notice; focus moves there from script",
    ("pages/meeting-import.css", ".sp-import-report-title:focus"): "tabindex=-1 heading; focus moves there from script",
    ("pages/projects.css", ".sp-repo-env-list:focus"): "tabindex=-1 list; focus moves there from script",
    ("pages/ai-spend-drill.css", ".sp-drill-open:focus-visible"): "ring on .sp-drill-row.is-link:focus-within",
    (
        "page-notice.css",
        ".sp-focus-landing:focus",
    ): "tabindex=-1 heading; focus moves there from script when the notice is closed",
}

_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_SUPPRESS = re.compile(r"(?<![-\w])outline(?:-style)?\s*:\s*(?:none|0(?:px)?)(?:\s+none)?\s*(?:!important\s*)?(?:;|$)")
_FOCUS = re.compile(r":focus(?:-visible|-within)?(?![-\w])")
_VISIBLE = re.compile(
    r"(?<![-\w])(?:outline\s*:\s*(?!none\b|0\b)\S|box-shadow\s*:\s*(?!none\b)\S|border(?:-[a-z]+)*-color\s*:)"
)
_ANCESTOR_FOCUS = re.compile(r"^(?P<ancestor>[^:]+?):(?:focus-within|has\([^)]*:focus(?:-visible)?\))$")


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _rules(path: Path) -> list[tuple[list[str], str]]:
    """Every rule of *path* as (selector parts, body); @media blocks are flattened."""
    # At-statements without a block (@import ...;) would otherwise prefix the next selector.
    css = re.sub(r"@[^{};]+;", "", _strip_comments(path.read_text(encoding="utf-8")))
    return [
        ([part.strip() for part in sel.split(",")], body)
        for sel, body in _RULE.findall(css)
        if not sel.strip().startswith("@")
    ]


def _restored(part: str, rules: list[tuple[list[str], str]]) -> bool:
    """Whether a rule other than *part*'s own puts a visible focus indicator on *part*."""
    base = _FOCUS.sub("", part).strip()
    for parts, body in rules:
        if not _VISIBLE.search(body):
            continue
        for other in parts:
            if other == part:
                continue
            if _FOCUS.search(other) and _FOCUS.sub("", other).strip() == base:
                return True
            ancestor = _ANCESTOR_FOCUS.match(other)
            if ancestor and base.startswith(ancestor.group("ancestor") + " "):
                return True
    return False


def suppressed_focus(path: Path) -> list[str]:
    """Selectors in *path* that drop the outline with nothing visible put back."""
    rules = _rules(path)
    name = str(path.relative_to(CSS_DIR))
    bad = []
    for parts, body in rules:
        if not _SUPPRESS.search(body):
            continue
        # A focus rule may swap the outline for a box-shadow or border in the same body.
        self_visible = bool(_VISIBLE.search(body))
        bad += [
            part
            for part in parts
            if (name, part) not in EXEMPT and not (self_visible and _FOCUS.search(part)) and not _restored(part, rules)
        ]
    return bad


@pytest.mark.parametrize("path", sorted(CSS_DIR.rglob("*.css")), ids=lambda p: str(p.relative_to(CSS_DIR)))
def test_outline_none_has_a_visible_replacement(path: Path) -> None:
    bad = suppressed_focus(path)
    assert not bad, (
        f"{path.relative_to(CSS_DIR)}: outline removed with no :focus-visible replacement in the same file "
        "(add one, or list a script-only focus target in EXEMPT with the reason):\n" + "\n".join(bad)
    )


@pytest.mark.parametrize(("where", "selector"), sorted(EXEMPT), ids=lambda v: str(v))
def test_exempt_rules_still_exist(where: str, selector: str) -> None:
    rules = _rules(CSS_DIR / where)
    assert any(selector in parts and _SUPPRESS.search(body) for parts, body in rules), (
        f"{selector} no longer drops the outline in {where}: remove it from EXEMPT"
    )


def test_guard_catches_a_bare_outline_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    css = tmp_path / "sample.css"
    css.write_text(
        ".a { outline: none; }\n"
        ".b { outline: 0; } .b:focus-visible { box-shadow: 0 0 0 2px red; }\n"
        ".c select { outline: none; } .c:focus-within { outline: 2px solid red; }\n"
        ".k input { outline: none; } .k:has(input:focus-visible) { outline: 2px solid red; }\n"
        ".d:focus { outline: none; } .d:focus-visible { outline: none; }\n"
        ".e:focus { outline: none; border-color: red; }\n"
        ".f { outline: none; box-shadow: 0 1px 2px grey; }\n"
        ".g { outline: 0px; } .h { outline-style: none; }\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(f"{__name__}.CSS_DIR", tmp_path)
    assert suppressed_focus(css) == [".a", ".d:focus", ".d:focus-visible", ".f", ".g", ".h"]


_STYLE_ATTR = re.compile(r"""(?<![-\w:])style=(["'])(.*?)\1""", re.S)
_INLINE_SUPPRESS = re.compile(r"(?<![-\w])outline\s*:\s*(?:none|0)\s*(?:;|$)")


@pytest.mark.parametrize("path", sorted(TEMPLATES.rglob("*.html")), ids=lambda p: str(p.relative_to(TEMPLATES)))
def test_no_inline_outline_none(path: Path) -> None:
    html = path.read_text(encoding="utf-8")
    bad = [style[:80] for _, style in _STYLE_ATTR.findall(html) if _INLINE_SUPPRESS.search(style)]
    assert not bad, f"{path.relative_to(TEMPLATES)}: inline outline:none removes the focus ring:\n" + "\n".join(bad)
