"""WCAG 2.2 AA contrast of the design tokens (frontend/css/tokens.css).

Every text or indicator colour pair the shared components draw is listed in
PAIRS with the threshold it must meet: 4.5:1 for text (1.4.3), 3:1 for control
edges, focus rings and state indicators (1.4.11, 2.4.7). The ratios are
computed from tokens.css itself, so changing a token re-checks every pair that
uses it. Translucent tokens (rgba) are composited over the pair's background; a
background written ``a@b`` is token *a* laid over token *b* (the default
base is --sp-bg-surface).

The app ships one theme today. A theme block in tokens.css (``[data-theme=...]``
or a ``prefers-color-scheme: dark`` media block) is picked up automatically: its
declarations override the light values and every pair is checked again.

A second check keeps the two patterns this replaced from coming back: the plain
accent as text, or white on an accent fill, outside the dark header, sidebar
and sign-in chrome.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

CSS_DIR = Path(__file__).resolve().parents[2] / "frontend" / "css"
TOKENS = CSS_DIR / "tokens.css"

TEXT = 4.5
NON_TEXT = 3.0

# (foreground, background, minimum ratio, where it is used)
PAIRS: list[tuple[str, str, float, str]] = [
    # Body text on the three light grounds.
    ("sp-text-primary", "sp-bg-surface", TEXT, "body text"),
    ("sp-text-secondary", "sp-bg-surface", TEXT, "secondary text, labels (.filter-label, sidebar labels)"),
    ("sp-text-secondary", "sp-bg-input", TEXT, "secondary text on read-only fields"),
    ("sp-text-muted", "sp-bg-surface", TEXT, "muted text, placeholders"),
    ("sp-text-muted", "sp-bg-page", TEXT, "muted text on the page"),
    ("sp-text-muted", "sp-bg-input", TEXT, "muted text in blockquotes, error details"),
    ("sp-text-muted", "sp-accent-subtle", TEXT, "muted text in selected rows"),
    ("sp-text-muted", "sp-accent-muted", TEXT, "muted text in highlighted rows and tinted fills"),
    ("sp-text-muted", "sp-accent-subtle@sp-bg-input", TEXT, "kanban lane footer while a card is dragged over it"),
    ("sp-text-muted", "sp-bg-elevated", TEXT, "muted text on cards, menus and tooltips (kanban, graph, timeline)"),
    ("sp-text-muted", "sp-info-subtle", TEXT, "muted text inside info panels"),
    ("sp-text-muted", "sp-warning-subtle", TEXT, "muted text inside warning panels"),
    ("sp-text-muted", "sp-danger-subtle", TEXT, "muted text inside error panels"),
    ("sp-text-muted", "sp-success-subtle", TEXT, "muted text inside success panels"),
    # Faded items (archived project card, disabled webhook, excluded AI usage entry, stale
    # notification): their text turns to --sp-text-faded on every ground they can have.
    ("sp-text-faded", "sp-bg-surface", TEXT, "faded rows: webhooks, AI usage entries, read notifications"),
    ("sp-text-faded", "sp-bg-page", TEXT, "archived project card"),
    ("sp-text-faded", "sp-bg-input", TEXT, "faded rows on hover, chips inside them"),
    ("sp-text-faded", "sp-accent-subtle", TEXT, "stale unread notification"),
    ("#FFFFFF", "sp-text-faded", TEXT, "kind pill of a stale mention or assignment (filled)"),
    ("sp-text-faded", "sp-bg-surface", NON_TEXT, "kind pill edge and stripe of a stale notification"),
    ("sp-text-secondary", "sp-border", TEXT, "neutral pills (.sp-sub-badge, claim and price status)"),
    ("sp-text-link", "sp-bg-surface", TEXT, "links, issue keys"),
    ("sp-text-link", "sp-bg-page", TEXT, "links on the page"),
    ("sp-text-link", "sp-bg-input", TEXT, "links on input-coloured panels"),
    ("sp-text-accent", "sp-bg-surface", TEXT, "active tabs, accent badges, timer"),
    ("sp-text-accent", "sp-bg-page", TEXT, "accent text on the page"),
    ("sp-text-accent", "sp-bg-input", TEXT, "inline code"),
    ("sp-text-accent", "sp-accent-subtle", TEXT, "accent badges (in progress, admin, task)"),
    ("sp-text-accent", "sp-accent-muted", TEXT, "accent text on tinted fills"),
    # Text on an accent fill: primary buttons, active tabs and pages, avatars.
    ("sp-accent-text", "sp-accent", TEXT, "primary button, active tab, avatar"),
    ("sp-accent-text", "sp-accent-hover", TEXT, "primary button hover"),
    # Status text on white and on its own panel (flash messages, badges).
    ("sp-success-text", "sp-bg-surface", TEXT, "success text"),
    ("sp-success-text", "sp-success-subtle", TEXT, ".flash-success, success badges"),
    ("sp-warning-text", "sp-bg-surface", TEXT, "warning text"),
    ("sp-warning-text", "sp-bg-page", TEXT, "warning text on the page"),
    ("sp-warning-text", "sp-bg-input", TEXT, "warning text on tinted panels"),
    ("sp-warning-text", "sp-warning-subtle", TEXT, ".flash-warning, warning badges"),
    ("sp-danger-text", "sp-bg-surface", TEXT, "error text"),
    ("sp-danger-text", "sp-danger-subtle", TEXT, ".flash-error, .sp-btn-sm.danger:hover"),
    ("sp-info-text", "sp-info-subtle", TEXT, ".flash-info"),
    ("#FFFFFF", "sp-danger", TEXT, ".sp-btn-danger"),
    ("#FFFFFF", "sp-success-text", TEXT, ".sp-btn-success"),
    # Calendar and timeline markers.
    ("sp-cal-risk-text", "sp-cal-risk-bg", TEXT, "at-risk marker badge"),
    ("sp-cal-risk-text", "sp-warning-subtle", TEXT, ".sp-tl-notice"),
    ("sp-cal-risk-text", "sp-bg-elevated", TEXT, ".sp-tl-tip-risk"),
    ("sp-cal-late-text", "sp-cal-late-bg", TEXT, "late marker badge"),
    ("sp-cal-late-text", "sp-bg-surface", TEXT, ".sp-tl-status-error"),
    ("sp-cal-today-text", "sp-cal-today-bg", TEXT, "today's chip"),
    ("sp-cal-off-text", "sp-bg-page", TEXT, "days off"),
    ("sp-cal-due", "sp-bg-surface", TEXT, "due item kind"),
    ("sp-cal-start", "sp-bg-surface", TEXT, "start item kind"),
    ("sp-cal-version", "sp-bg-surface", TEXT, "version item kind"),
    ("sp-cal-sprint", "sp-bg-surface", TEXT, "sprint item kind"),
    ("sp-cal-recurring", "sp-bg-surface", TEXT, "recurring item kind"),
    ("sp-cal-meeting", "sp-bg-surface", TEXT, "meeting item kind"),
    ("sp-text-primary", "sp-cal-meeting-tint", TEXT, "meeting block and ribbon title"),
    ("sp-text-primary", "sp-cal-due-tint", TEXT, "ribbon title"),
    ("sp-text-primary", "sp-cal-sprint-tint", TEXT, "ribbon title"),
    ("sp-cal-dot-text", "sp-text-secondary", TEXT, "month count dot"),
    # Dark chrome: sidebar and header.
    ("sp-text-sidebar", "sp-bg-sidebar", TEXT, "sidebar items"),
    ("sp-text-sidebar-active", "sp-bg-sidebar-hover", TEXT, "sidebar item hover"),
    ("sp-accent", "sp-bg-sidebar", TEXT, "active sidebar item"),
    ("sp-accent", "sp-bg-header", TEXT, "header timer"),
    ("sp-text-inverse-muted", "sp-bg-header", TEXT, "header search placeholder, sign-in footer"),
    # Non-text: control edges, focus, checked state.
    ("sp-border-control", "sp-bg-surface", NON_TEXT, "field and select borders"),
    ("sp-border-control", "sp-bg-page", NON_TEXT, "field borders on the page"),
    ("sp-border-control", "sp-bg-input", NON_TEXT, "edges of fields filled with --sp-bg-input, checkbox boxes"),
    ("sp-accent-strong", "sp-bg-input", NON_TEXT, "selected tab edge on the tab track"),
    ("sp-accent-strong", "sp-bg-page", NON_TEXT, "selected chip and row borders"),
    ("sp-border-focus", "sp-bg-surface", NON_TEXT, "focus ring"),
    ("sp-border-focus", "sp-bg-page", NON_TEXT, "focus ring on the page"),
    ("sp-border-focus", "sp-bg-input", NON_TEXT, "focus ring on input-coloured panels"),
    ("sp-border-focus-inverse", "sp-bg-header", NON_TEXT, "focus ring in the header"),
    ("sp-border-focus-inverse", "sp-bg-sidebar", NON_TEXT, "focus ring in the sidebar"),
    ("sp-border-inverse-control", "sp-bg-header-field@sp-bg-header", NON_TEXT, "header search field edge"),
    ("sp-text-inverse-muted", "sp-bg-header-field@sp-bg-header", TEXT, "header search placeholder and shortcut"),
    ("sp-accent", "sp-accent-muted@sp-bg-header", TEXT, "active font-size button"),
    ("sp-accent", "sp-bg-sidebar-active@sp-bg-sidebar", TEXT, "active sidebar item"),
    ("sp-accent-strong", "sp-bg-surface", NON_TEXT, "checked checkbox, switch on"),
    ("#FFFFFF", "sp-accent-strong", NON_TEXT, "check mark on a checked box"),
    ("sp-accent-text", "sp-accent", NON_TEXT, "icon on an accent fill"),
    ("sp-success-text", "sp-bg-surface", NON_TEXT, "page notice edge and check mark (page-notice.css)"),
    ("sp-success-text", "sp-bg-page", NON_TEXT, "page notice edge against the page"),
]

_DECL = re.compile(r"--([\w-]+)\s*:\s*([^;]+);")
_VAR = re.compile(r"var\(\s*--([\w-]+)\s*(?:,[^)]*)?\)")
_RGBA = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+)\s*)?\)")


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _block(css: str, start: int) -> str:
    """The text between the brace at or after *start* and its match."""
    open_at = css.index("{", start)
    depth = 0
    for i in range(open_at, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[open_at + 1 : i]
    raise AssertionError("unbalanced braces in tokens.css")


def _themes() -> dict[str, dict[str, str]]:
    css = _strip_comments(TOKENS.read_text(encoding="utf-8"))
    light = dict(_DECL.findall(_block(css, css.index(":root"))))
    themes = {"light": light}
    for match in re.finditer(r"\[data-theme=[\"']?([\w-]+)[\"']?\]|prefers-color-scheme:\s*dark", css):
        name = match.group(1) or "dark"
        themes[name] = {**light, **dict(_DECL.findall(_block(css, match.end())))}
    return themes


THEMES = _themes()

Rgba = tuple[float, float, float, float]


def _resolve(tokens: dict[str, str], value: str, seen: frozenset[str] = frozenset()) -> str:
    value = value.strip()
    match = _VAR.fullmatch(value)
    if not match:
        return value
    name = match.group(1)
    assert name not in seen, f"var() cycle at --{name}"
    assert name in tokens, f"--{name} is not defined in tokens.css"
    return _resolve(tokens, tokens[name], seen | {name})


def _colour(tokens: dict[str, str], ref: str) -> Rgba:
    value = ref if ref.startswith("#") else _resolve(tokens, tokens.get(ref, f"<missing --{ref}>"))
    if value.startswith("#"):
        hex_ = value[1:]
        if len(hex_) == 3:
            hex_ = "".join(c * 2 for c in hex_)
        assert len(hex_) == 6, f"{ref}: {value} is not #rgb or #rrggbb"
        r, g, b = (int(hex_[i : i + 2], 16) for i in (0, 2, 4))
        return (r, g, b, 1.0)
    match = _RGBA.fullmatch(value)
    assert match, f"{ref}: cannot read colour {value!r}"
    r, g, b = (int(match.group(i)) for i in (1, 2, 3))
    return (r, g, b, float(match.group(4) or 1))


def _over(top: Rgba, bottom: Rgba) -> Rgba:
    r, g, b, a = top
    return (
        r * a + bottom[0] * (1 - a),
        g * a + bottom[1] * (1 - a),
        b * a + bottom[2] * (1 - a),
        1.0,
    )


def _luminance(c: Rgba) -> float:
    def channel(v: float) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(c[0]) + 0.7152 * channel(c[1]) + 0.0722 * channel(c[2])


def contrast_ratio(tokens: dict[str, str], fg: str, bg: str) -> float:
    """WCAG contrast of *fg* drawn on *bg* (``a@b``: a laid over b, else over the surface)."""
    bg, _, base = bg.partition("@")
    ground = _over(_colour(tokens, base or "sp-bg-surface"), _colour(tokens, "sp-bg-surface"))
    back = _over(_colour(tokens, bg), ground)
    front = _over(_colour(tokens, fg), back)
    hi, lo = sorted((_luminance(front), _luminance(back)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("theme", sorted(THEMES))
@pytest.mark.parametrize(("fg", "bg", "minimum", "use"), PAIRS, ids=[f"{p[0]}-on-{p[1]}" for p in PAIRS])
def test_token_pair_meets_aa(theme: str, fg: str, bg: str, minimum: float, use: str) -> None:
    ratio = contrast_ratio(THEMES[theme], fg, bg)
    assert ratio >= minimum, f"{theme}: {fg} on {bg} is {ratio:.2f}:1, needs {minimum}:1 ({use})"


def test_contrast_maths_matches_known_values() -> None:
    tokens = {"black": "#000000", "white": "#FFFFFF", "sp-bg-surface": "#FFFFFF", "grey": "#777777"}
    assert contrast_ratio(tokens, "black", "white") == pytest.approx(21.0)
    assert contrast_ratio(tokens, "grey", "white") == pytest.approx(4.48, abs=0.01)


# Guards: the two patterns this replaced must not come back. Light surfaces
# never get the plain accent (or a status base colour) as text, nor white on
# an accent fill; the dark chrome (header bar, sidebar, sign-in background)
# never gets the dark --sp-text-accent. Checked per CSS rule, by selector.
_DARK_SELECTOR = re.compile(
    r"^(?:body\.standalone|\.sidebar|\.header(?![-\w])|\.header-(?:search|timer|icon-btn|user)(?![-\w])"
    r"|\.font-toggle|\.login-footer|\.login-brand|\.app-footer--standalone)"
)
_LIGHT_ONLY_TEXT = re.compile(r"(?<![-\w])color:\s*var\(--sp-(?:accent(?:-hover)?|success|warning|danger)\s*[,)]")
_DARK_ONLY_TEXT = re.compile(r"(?<![-\w])color:\s*var\(--sp-text-accent\)")
_ACCENT_FILL = re.compile(r"background(?:-color)?:\s*var\(--sp-accent(?:-hover)?\)")
_WHITE_TEXT = re.compile(r"(?<![-\w])color:\s*(?:white|#fff\b|#ffffff\b)", re.I)
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _rules(path: Path) -> list[tuple[str, str]]:
    css = _strip_comments(path.read_text(encoding="utf-8"))
    return [(sel.strip(), body) for sel, body in _RULE.findall(css) if not sel.strip().startswith("@")]


def _is_dark(selector: str) -> bool:
    parts = [s.strip() for s in selector.split(",")]
    return all(_DARK_SELECTOR.match(p) and ".dropdown-menu" not in p for p in parts)


def _problems(selector: str, body: str) -> list[str]:
    found = []
    if _is_dark(selector):
        if _DARK_ONLY_TEXT.search(body):
            found.append("--sp-text-accent on the dark chrome is about 3:1; use --sp-accent")
    elif _LIGHT_ONLY_TEXT.search(body):
        found.append("plain accent or status base colour as text on a light surface; use the *-text token")
    if _ACCENT_FILL.search(body) and _WHITE_TEXT.search(body):
        found.append("white on an accent fill is 2.6:1; use --sp-accent-text")
    return found


_CSS_FILES = [p for p in sorted(CSS_DIR.rglob("*.css")) if p.name != "tokens.css"]


@pytest.mark.parametrize("path", _CSS_FILES, ids=lambda p: str(p.relative_to(CSS_DIR)))
def test_css_rules_use_the_contrast_safe_tokens(path: Path) -> None:
    bad = [f"{sel}: {msg}" for sel, body in _rules(path) for msg in _problems(sel, body)]
    assert not bad, f"{path.name}:\n" + "\n".join(bad)


TEMPLATES = CSS_DIR.parents[1] / "specivo" / "templates"
_STYLE_ATTR = re.compile(r"""(?<![-\w:])style=(["'])(.*?)\1""", re.S)
_CONTROL_TAG = re.compile(r"<(?:input|select|textarea)\b[^>]*>", re.S)
_WEAK_CONTROL_EDGE = re.compile(r"border:\s*1px solid var\(--sp-border\)\s*[;\"']")


@pytest.mark.parametrize("path", sorted(TEMPLATES.rglob("*.html")), ids=lambda p: str(p.relative_to(TEMPLATES)))
def test_inline_styles_use_the_contrast_safe_tokens(path: Path) -> None:
    html = path.read_text(encoding="utf-8")
    bad = [f"style={style[:80]!r}: {msg}" for _, style in _STYLE_ATTR.findall(html) for msg in _problems("", style)]
    bad += [
        f"{tag[:80]!r}: a field edge in --sp-border is 1.3:1; use --sp-border-control"
        for tag in _CONTROL_TAG.findall(html)
        if _WEAK_CONTROL_EDGE.search(tag)
    ]
    assert not bad, f"{path.name}:\n" + "\n".join(bad)


# The issue page tab row sits on the page background. The open tab is told
# apart from the others by its accent text and its underline, so both have to
# hold up on that ground; the closed tabs and their counts are text too.
_ISSUE_TABS_CSS = CSS_DIR / "pages" / "issue-detail.css"
_ISSUE_TAB_COLOURS = [
    (".activity-tab", "color", TEXT),
    (".activity-tab.active", "color", TEXT),
    (".activity-tab.active", "border-bottom-color", NON_TEXT),
    (".activity-tab .tab-count", "color", TEXT),
]


@pytest.mark.parametrize("theme", sorted(THEMES))
@pytest.mark.parametrize(("selector", "prop", "minimum"), _ISSUE_TAB_COLOURS, ids=lambda v: str(v))
def test_issue_tab_state_is_legible_on_the_page(theme: str, selector: str, prop: str, minimum: float) -> None:
    # _rules flattens @media blocks (the forced-colours rules use system colours): take the
    # first rule of the selector that sets a token for the property.
    token = re.compile(rf"(?<![-\w]){re.escape(prop)}:\s*var\(--([\w-]+)\)")
    bodies = [body for sel, body in _rules(_ISSUE_TABS_CSS) if sel == selector]
    assert bodies, f"{selector} is not in {_ISSUE_TABS_CSS.name}"
    match = next((m for m in map(token.search, bodies) if m), None)
    assert match, f"{selector} {{ {prop} }} must be a design token"
    ratio = contrast_ratio(THEMES[theme], match.group(1), "sp-bg-page")
    assert ratio >= minimum, f"{theme}: {selector} {prop} --{match.group(1)} is {ratio:.2f}:1 on the page"


# Faded items change colour, never opacity: opacity takes their muted text to about 2-3:1.
# Each state names itself in words as well (the archived pill, "disabled", the "Excluded"
# badge, "No longer in this view"), so it is not told by colour alone.
_FADED_STATES = [
    (CSS_DIR / "pages" / "notifications.css", "sp-notif-stale"),
    (CSS_DIR / "pages" / "notifications.css", "sp-notif-inaccessible"),
    (CSS_DIR / "pages" / "ai-usage.css", "sp-aiu-excluded"),
    (CSS_DIR / "pages" / "projects.css", "sp-webhook-off"),
    (CSS_DIR / "pages" / "projects.css", "project-card-archived"),
]
_OPACITY = re.compile(r"(?<![-\w])opacity\s*:")


@pytest.mark.parametrize(("path", "state"), _FADED_STATES, ids=[s for _, s in _FADED_STATES])
def test_faded_states_use_the_faded_text_token_not_opacity(path: Path, state: str) -> None:
    rules = [(sel, body) for sel, body in _rules(path) if re.search(rf"\.{state}(?![-\w])", sel)]
    assert rules, f".{state} has no rule in {path.name}"
    assert not [sel for sel, body in rules if _OPACITY.search(body)], f".{state} must not fade with opacity"
    assert any("var(--sp-text-faded)" in body for _, body in rules), f".{state} must use --sp-text-faded"


# The bare error page (errors/error.html, body.standalone) sits on the dark sign-in
# background. Its text is the page's dark text, so the card has to carry a light ground of
# its own, like .login-card; every text colour on it is checked against that ground.
_AUTH_CSS = CSS_DIR / "pages" / "auth.css"
_STANDALONE_ERROR_CARD = ".error-content--standalone .error-card"
_ERROR_TEXT = [".error-title", ".error-message", ".error-code.e404", ".error-code.e403", ".error-code.e500"]


def _token_of(selector: str, prop: str) -> str:
    token = re.compile(rf"(?<![-\w]){re.escape(prop)}:\s*var\(--([\w-]+)\)")
    match = next((m for sel, body in _rules(_AUTH_CSS) if sel == selector for m in [token.search(body)] if m), None)
    assert match, f"{selector} {{ {prop} }} must be a design token in {_AUTH_CSS.name}"
    return match.group(1)


@pytest.mark.parametrize("theme", sorted(THEMES))
@pytest.mark.parametrize("selector", _ERROR_TEXT)
def test_standalone_error_page_text_is_legible(theme: str, selector: str) -> None:
    ground = _token_of(_STANDALONE_ERROR_CARD, "background")
    colour = _token_of(selector, "color")
    ratio = contrast_ratio(THEMES[theme], colour, ground)
    assert ratio >= TEXT, f"{theme}: {selector} --{colour} on the error card --{ground} is {ratio:.2f}:1"
