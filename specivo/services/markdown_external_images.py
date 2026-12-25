"""Apply the external images policy to sanitized Markdown HTML.

Runs on the sanitizer's output, so it sees every ``<img>``, those written as
Markdown and those written as raw HTML alike. That output is regular:
nh3 serialises each attribute in double quotes and escapes ``<``, ``>``
and ``"`` inside values and text, so a tag never contains a bare ``>`` and
the patterns below cannot be fooled by attribute or text content.

An image from another site that the policy does not allow becomes a link to
it (alt text plus "External image from <host>, blocked by your
administrator"), opened in a new tab without a referrer, so the reader
decides whether to contact that site. Only an http(s) URL becomes a link,
so a blocked value can never turn into a ``javascript:`` link. An image
already inside a link becomes the same text without a link of its own,
since links do not nest.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urlsplit

from specivo.core.i18n import gettext as _
from specivo.services.external_images import ExternalImagesPolicy, current_policy, external_target, own_origin

# An opening or closing ``<a>`` tag, or an ``<img>`` tag, in nh3 output.
_TAG_RE = re.compile(r"<(/?)(a|img)\b([^>]*)>")
_ATTR_RE = re.compile(r'([a-z-]+)="([^"]*)"')


def apply_image_policy(markup: str, policy: ExternalImagesPolicy, own_origin: str | None) -> str:
    """*markup* with each image from another site the policy does not allow replaced by a placeholder."""
    if "<img" not in markup:
        return markup
    depth = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal depth
        closing, tag, attributes = match.groups()
        if tag == "a":
            depth = max(depth - 1, 0) if closing else depth + 1
            return match[0]
        values = {name: html.unescape(value) for name, value in _ATTR_RE.findall(attributes)}
        target = external_target(values.get("src", ""), own_origin)
        if target is None or (target and policy.allows(target)):
            return match[0]
        return _placeholder(target, values.get("alt", ""), inside_link=depth > 0)

    return _TAG_RE.sub(replace, markup)


def apply_current_image_policy(markup: str) -> str:
    """:func:`apply_image_policy` with the policy of the current request and this instance's URL."""
    return apply_image_policy(markup, current_policy(), own_origin())


def _placeholder(url: str, alt: str, *, inside_link: bool) -> str:
    host = (urlsplit(url).hostname or "") if url else ""
    if host:
        notice = _("External image from %(host)s, blocked by your administrator") % {"host": host}
    else:
        notice = _("External image, blocked by your administrator")
    label = f'<span class="sp-external-image-alt">{html.escape(alt)}</span> ' if alt.strip() else ""
    body = f'{label}<span class="sp-external-image-note">{html.escape(notice)}</span>'
    if inside_link or not url:
        return f'<span class="sp-external-image" data-testid="external-image-blocked">{body}</span>'
    new_tab = html.escape(_("(opens in a new tab)"))
    return (
        f'<a class="sp-external-image" data-testid="external-image-blocked" href="{html.escape(url)}"'
        f' target="_blank" rel="noopener noreferrer nofollow">{body}'
        f'<span class="sp-visually-hidden"> {new_tab}</span></a>'
    )
