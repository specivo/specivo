"""Wiki links in Markdown: ``[[Page]]``, ``[[KEY:Page]]`` and bare ``wiki:KEY/slug`` mentions.

The inline patterns the renderer (:mod:`specivo.services.markdown_service`)
and the link parse (``extract_links``) share:

- ``[[Page]]`` and ``[[Page|label]]`` link to a page of the text's own wiki;
- ``[[KEY:Page]]`` and ``[[KEY:Page|label]]`` link to a page of project
  ``KEY``'s wiki, where ``KEY`` is a current project key or a retired key of
  a renamed project, in any case. A first part that names no project stays
  part of the title (``[[Q3: Plans]]`` is the page "Q3: Plans" of the own
  wiki), so titles with a colon keep working;
- ``wiki:KEY/slug`` written in text (the form ``specivo_get_links`` prints) is
  a mention of that page.

Which written keys name a project, and the key a link to it shows, is decided
before the render, for one reader: :func:`specivo.services.wiki_link_keys.resolve_wiki_link_keys`
maps each written key (upper case) of a project whose wiki the reader may read
to its current key (so a link written with a retired key goes to the page
under its current one). A project the reader may not read is not in the
mapping, exactly like a key no project has, so nothing on the page tells the
two apart.

Without a mapping (a caller that cannot resolve keys), ``[[KEY:Page]]`` is
read as a title of the own wiki, as before cross-project links existed, and a
``wiki:KEY/slug`` mention links under the key as written.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from xml.etree.ElementTree import Element

import markdown as _md
from markdown.extensions import Extension
from markdown.inlinepatterns import InlineProcessor

from specivo.services.entity_link_refs import RefError, split_project_prefix
from specivo.services.entity_link_types import WIKI_PAGE, parse_item_ref, wiki_url
from specivo.services.wiki_utils import WIKI_LINK_RE, slugify

#: What Python-Markdown leaves in text for a backslash escape it has read.
ESCAPED_CHAR_RE = re.compile("\x02(\\d+)\x03")

#: A bare ``wiki:KEY/slug`` mention: not inside a word, a path or a URL (``/``, ``:``, ``.``, ``-``, ``@``
#: before it), and the slug in the characters slugs are made of. The registry's parser reads the match.
WIKI_MENTION_PATTERN = r"(?<![\w/:.@-])wiki:[A-Za-z][A-Za-z0-9_]{0,127}/[A-Za-z0-9][A-Za-z0-9_-]*"
_WIKI_MENTION_RE = re.compile(WIKI_MENTION_PATTERN)

#: The most distinct keys a text set is asked about; more are ignored (left as titles of the own wiki).
#: The stored graph has no such cap, so past it a page may show a title where the graph has a link.
MAX_WIKI_LINK_KEYS = 200


def wiki_link_target(written: str, own_key: str, link_keys: Mapping[str, str] | None) -> tuple[str, str]:
    """``(project key, slug)`` of the page ``[[written]]`` links to, in a text of *own_key*'s wiki.

    ``KEY:Page`` goes to ``KEY``'s wiki when *link_keys* knows ``KEY``;
    anything else is a title of the own wiki.
    """
    prefix = split_project_prefix(written)
    if prefix is not None and link_keys is not None and prefix[0] in link_keys:
        return link_keys[prefix[0]], slugify(prefix[1])
    return own_key, slugify(written)


def parse_wiki_mention(text: str) -> tuple[str, str] | None:
    """``("ACME", "release-process")`` of a ``wiki:ACME/release-process`` mention, through the ref grammar."""
    try:
        ref = parse_item_ref(text)
    except RefError:
        return None
    slug = slugify(str(ref.key))
    if ref.type != WIKI_PAGE or ref.project_key is None or not slug:
        return None
    return ref.project_key, slug


def wiki_link_key_candidates(texts: Iterable[str | None]) -> set[str]:
    """The project keys (upper case) that ``[[KEY:Page]]`` links and ``wiki:KEY/slug`` mentions in *texts* name.

    A scan of the text as written, code included: a superset of what the
    render reads, which only costs a key that is asked about and not used.
    At most :data:`MAX_WIKI_LINK_KEYS` keys.
    """
    keys: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in WIKI_LINK_RE.finditer(text):
            prefix = split_project_prefix(match.group(1))
            if prefix is not None:
                keys.add(prefix[0])
        if "wiki:" in text.lower():
            for match in _WIKI_MENTION_RE.finditer(text):
                mention = parse_wiki_mention(match.group(0))
                if mention is not None:
                    keys.add(mention[0])
        if len(keys) >= MAX_WIKI_LINK_KEYS:
            break
    return set(sorted(keys)[:MAX_WIKI_LINK_KEYS])


class WikiLinkInlineProcessor(InlineProcessor):
    """Link ``[[Page]]``, ``[[Page|label]]`` and ``[[KEY:Page]]`` in parsed text to the page's wiki URL.

    An inline pattern only sees text Python-Markdown parses as Markdown, so
    code spans, fenced and indented code blocks and raw HTML blocks (stashed
    before inline parsing) keep their brackets as written. The link reads the
    label, or else the target, as Markdown link text does: emphasis in it is
    rendered, ``<`` and ``>`` are shown as written, and backslash escapes hold.
    The slug is made from the target as the author wrote it.
    """

    def __init__(
        self,
        md: _md.Markdown,
        project_key: str,
        link_keys: Mapping[str, str] | None = None,
        found: list[tuple[str, str | None]] | None = None,
        made: set[int] | None = None,
    ) -> None:
        super().__init__(WIKI_LINK_RE.pattern, md)
        self.project_key = project_key
        self.link_keys = link_keys
        self.found = found
        self.made = made

    def _written(self, text: str) -> str:
        """Return *text* with its escapes and code spans read back as the author typed them."""
        return ESCAPED_CHAR_RE.sub(lambda e: "\\" + chr(int(e.group(1))), self.unescape(text))

    def handleMatch(  # type: ignore[override]  # as in the stubs  # noqa: N802
        self,
        m: re.Match[str],
        data: str,  # noqa: ARG002
    ) -> tuple[Element | None, int | None, int | None]:
        target = m.group(1).strip()
        label = (m.group(2) or "").strip() or target
        written = self._written(target)
        if self.found is not None:
            self.found.append((written, self._written(m.group(2)).strip() if m.group(2) else None))
        project_key, slug = wiki_link_target(written, self.project_key, self.link_keys)
        element = Element("a", {"href": f"/projects/{project_key}/wiki/{slug}/"})
        # As entities, so the entity pattern shows them as written rather than
        # the inline HTML pattern reading a tag.
        element.text = label.replace("<", "&lt;").replace(">", "&gt;")
        if self.made is not None:
            self.made.add(id(element))
        return element, m.start(0), m.end(0)


class WikiLinkExtension(Extension):
    def __init__(
        self,
        project_key: str,
        link_keys: Mapping[str, str] | None = None,
        found: list[tuple[str, str | None]] | None = None,
        made: set[int] | None = None,
    ) -> None:
        super().__init__()
        self.project_key = project_key
        self.link_keys = link_keys
        self.found = found
        self.made = made

    def extendMarkdown(self, md: _md.Markdown) -> None:  # Python-Markdown API  # noqa: N802
        # Below backticks (190) and escapes (180), so code spans and escaped
        # brackets are settled first; above references (170) and links (160),
        # which would otherwise read ``[[Page]]`` as bracketed text.
        md.inlinePatterns.register(
            WikiLinkInlineProcessor(md, self.project_key, self.link_keys, self.found, self.made), "wiki_links", 175
        )


class WikiMentionInlineProcessor(InlineProcessor):
    """Link a bare ``wiki:KEY/slug`` in parsed text to the page, as ``KEY-123`` is linked to the issue.

    Like issue refs: never in code, raw HTML or link text (``ANCESTOR_EXCLUDES``),
    and a URL is already a link when this pattern runs. A key *link_keys*
    does not hold (no project has it, or the reader may not read its wiki)
    is left as text.
    """

    ANCESTOR_EXCLUDES = ("a",)

    def __init__(self, md: _md.Markdown, link_keys: Mapping[str, str] | None) -> None:
        super().__init__(WIKI_MENTION_PATTERN, md)
        self.link_keys = link_keys

    def handleMatch(  # type: ignore[override]  # as in the stubs  # noqa: N802
        self,
        m: re.Match[str],
        data: str,  # noqa: ARG002
    ) -> tuple[Element | None, int | None, int | None]:
        mention = parse_wiki_mention(m.group(0))
        if mention is None:
            return None, None, None
        written_key, slug = mention
        if self.link_keys is None:
            project_key = written_key
        elif written_key in self.link_keys:
            project_key = self.link_keys[written_key]
        else:
            return None, None, None
        element = Element("a", {"href": wiki_url(project_key, slug)})
        element.text = m.group(0)
        return element, m.start(0), m.end(0)


class WikiMentionExtension(Extension):
    def __init__(self, link_keys: Mapping[str, str] | None) -> None:
        super().__init__()
        self.link_keys = link_keys

    def extendMarkdown(self, md: _md.Markdown) -> None:  # Python-Markdown API  # noqa: N802
        # Just above issue refs (5) and below every built-in pattern, bare URLs (75) included,
        # so a ``wiki:`` inside a link or URL is already link text when this runs.
        md.inlinePatterns.register(WikiMentionInlineProcessor(md, self.link_keys), "wiki_mentions", 6)
