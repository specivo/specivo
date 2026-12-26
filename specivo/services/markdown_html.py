"""HTML allowlist for the shared Markdown renderer."""

import re
from html import unescape
from urllib.parse import unquote

import nh3
from pygments.lexers import get_all_lexers
from pygments.token import STANDARD_TYPES

from specivo.core.app_url import base_path, prefixed

_ALLOWED_TAGS: set[str] = {
    "p",
    "br",
    "hr",
    "a",
    "strong",
    "em",
    "b",
    "i",
    "u",
    "s",
    "del",
    "code",
    "pre",
    "blockquote",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "img",
    "div",
    "span",
    "mark",
    "sup",
    "sub",
    "dl",
    "dt",
    "dd",
}

_ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href", "title", "id"},
    "img": {"src", "alt", "title", "width", "height"},
    "th": {"align", "colspan", "rowspan"},
    "td": {"align", "colspan", "rowspan"},
    "h1": {"id"},
    "h2": {"id"},
    "h3": {"id"},
    "h4": {"id"},
    "h5": {"id"},
    "h6": {"id"},
}


_ID_PREFIX = "user-content-"
_MERMAID_CLASS = "sp-mermaid"

# The active extensions emit toc's wrapper and Pygments' token and line-number
# markup. Fences without Pygments use language-<lexer alias>. Markdown tables
# emit no classes, and task lists, admonitions and footnotes are not enabled.
_ALLOWED_CLASSES: dict[str, set[str]] = {
    "div": {"toc", "codehilite", "linenodiv"},
    "span": (set(STANDARD_TYPES.values()) - {""}) | {"hll", "linenos", "normal", "special", "filename"},
    "table": {"codehilitetable"},
    "td": {"linenos", "code"},
    "th": {"filename"},
    "code": {f"language-{alias}" for _, aliases, _, _ in get_all_lexers(plugins=False) for alias in aliases},
    "pre": {_MERMAID_CLASS},
}


# nh3 serializes attributes with double quotes and escapes quotes and angle
# brackets in their values. Match complete attributes before href so text in
# another attribute cannot look like the start of a link.
_ANCHOR_HREF = re.compile(r'(<a(?: [a-z-]+="[^"<>]*")*? href=")([^"<>]*)"')


def _rewrite_fragment_links(html: str, ids: set[str]) -> str:
    """Retarget links to IDs in this Markdown fragment, including forward references."""

    def replace_href(match: re.Match[str]) -> str:
        href = match[2].strip(" \t\r\n\f")
        if href.startswith("#") and unquote(unescape(href[1:])) in ids:
            return f'{match[1]}#{_ID_PREFIX}{href[1:]}"'
        return match[0]

    return _ANCHOR_HREF.sub(replace_href, html) if ids else html


def sanitize_html(html: str, mermaid_marker: str | None = None) -> str:
    """Apply the allowlist and rewrite user anchors and root-relative URLs."""
    base = base_path()
    ids: set[str] = set()

    def filter_attribute(tag: str, attribute: str, value: str) -> str | None:
        if tag == "pre" and attribute == "class":
            # The fence preprocessor supplies a fresh marker for each render.
            # nh3 checks the replacement against allowed_classes.
            return _MERMAID_CLASS if value == mermaid_marker else None
        if attribute == "id":
            if not value:
                return None
            ids.add(value)
            return f"{_ID_PREFIX}{value}"
        if base and attribute in ("href", "src") and value.startswith("/") and not value.startswith(("//", "/\\")):
            return prefixed(value)
        return value

    clean = nh3.clean(
        html,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRIBUTES,
        allowed_classes=_ALLOWED_CLASSES,
        link_rel="noopener noreferrer",
        url_schemes={"http", "https", "mailto"},
        attribute_filter=filter_attribute,
    )
    return _rewrite_fragment_links(clean, ids)
