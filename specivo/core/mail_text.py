"""Shared conversion of mail HTML to plain text."""

import re
from html.parser import HTMLParser


class HtmlTextExtractor(HTMLParser):
    _BLOCKS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote", "pre"})
    _SKIP = frozenset({"head", "style", "script", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skipping = max(0, self._skipping - 1)
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def html_to_text(body_html: str) -> str:
    """The text of an HTML body, one paragraph per block, for the text part."""
    parser = HtmlTextExtractor()
    parser.feed(body_html)
    parser.close()
    text = normalize_html_text(parser.parts)
    return text + "\n" if text else ""


def normalize_html_text(parts: list[str], *, keep_signature_delimiter: bool = False) -> str:
    """Fold HTML whitespace and preserve the block boundaries added by the parser."""
    lines = [
        "-- " if keep_signature_delimiter and line == "-- " else " ".join(line.split())
        for line in "".join(parts).splitlines()
    ]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
