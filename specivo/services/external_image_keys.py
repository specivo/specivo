"""Keys of external image copies: an HMAC of the URL, and where a page loads the copy from.

Kept apart from :mod:`specivo.services.external_image_copies` (models, the
database) so Markdown rendering can name a copy without importing them.
The key is an HMAC-SHA256 of the URL under a key derived from SECRET_KEY for
this use only, so nobody can name the copy of a URL without having read a
page that holds it.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from functools import lru_cache
from urllib.parse import quote

from specivo.core.app_url import prefixed
from specivo.core.config import get_settings
from specivo.core.secret_box import derive_key

ROUTE_PREFIX = "/external-images/"
_KEY_RE = re.compile(r"[0-9a-f]{64}")


@lru_cache(maxsize=4)
def _hmac_key(secret_key: str) -> bytes:
    return derive_key(secret_key, "external-image-copy")


def copy_key(url: str) -> str:
    """The key of the copy of *url* (64 hex characters)."""
    return hmac.new(_hmac_key(get_settings().secret_key), url.encode("utf-8"), hashlib.sha256).hexdigest()


def is_key(value: str) -> bool:
    return _KEY_RE.fullmatch(value) is not None


def key_matches(key: str, url: str) -> bool:
    """Whether *key* is the key of *url* (constant time)."""
    return hmac.compare_digest(key, copy_key(url))


def copy_src(url: str) -> str:
    """Where a rendered page loads the copy of *url* from (the route queues the copy if there is none yet)."""
    return f"{prefixed(ROUTE_PREFIX + copy_key(url) + '/')}?u={quote(url, safe='')}"
