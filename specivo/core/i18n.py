"""Internationalization (i18n) infrastructure for Specivo.

Provides:
- Per-request locale activation via ``ContextVar`` (async-safe).
- ``gettext()`` / ``ngettext()`` / ``pgettext()`` for immediate translation.
- ``gettext_lazy()`` / ``LazyString`` for deferred translation (module-level constants).
- Translation catalog loading and caching with multi-package merging.
- ``format_date()`` / ``format_datetime()`` / ``join_date_time()`` for dates in the active locale.
- ``format_duration()`` for measured durations (hours and minutes, decimal hours from ten hours).

Usage::

    from specivo.core.i18n import gettext as _, gettext_lazy as _l

    # Immediate translation (inside a request handler)
    message = _("Not found")

    # Lazy translation (module-level constant, evaluated per-request)
    DEFAULT_ERROR = _l("Something went wrong")
"""

from __future__ import annotations

import gettext as gettext_module
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from babel.core import UnknownLocaleError
from babel.support import Translations

logger = logging.getLogger(__name__)

#: What Babel raises for a locale it cannot use: an unknown one, a malformed
#: identifier, or none at all. Formatting falls back to English on these only.
LOCALE_ERRORS: tuple[type[Exception], ...] = (UnknownLocaleError, ValueError, TypeError)
#: A catalog that cannot be loaded: an unusable locale or an unreadable file.
_CATALOG_ERRORS: tuple[type[Exception], ...] = (*LOCALE_ERRORS, OSError)

# ---------------------------------------------------------------------------
# Locale ContextVar — per-task isolation for async safety
# ---------------------------------------------------------------------------

_current_locale: ContextVar[str] = ContextVar("_current_locale", default="en")


def activate(locale: str) -> None:
    """Set the active locale for the current async task / thread."""
    _current_locale.set(locale)


def deactivate() -> None:
    """Reset the active locale to the default ('en')."""
    _current_locale.set("en")


def get_locale() -> str:
    """Return the currently active locale."""
    return _current_locale.get()


# ---------------------------------------------------------------------------
# Translation catalog loading and caching
# ---------------------------------------------------------------------------

_LOCALE_DIR = Path(__file__).resolve().parent.parent / "locale"

# Extra locale directories registered by plugins: (path, domain)
_extra_locale_dirs: list[tuple[Path, str]] = []

# Cache: locale -> merged translations (NullTranslations when no catalog exists)
_translations_cache: dict[str, gettext_module.NullTranslations] = {}

_CORE_DOMAIN = "specivo"


def _load_translations(locale: str) -> gettext_module.NullTranslations:
    """Load and merge translation catalogs for *locale*.

    Loads the core catalog from ``specivo/locale/``, then merges any
    plugin catalogs registered in ``_extra_locale_dirs``.

    Results are cached in ``_translations_cache``.
    """
    if locale in _translations_cache:
        return _translations_cache[locale]

    # Load core translations
    core_trans = Translations.load(str(_LOCALE_DIR), [locale], _CORE_DOMAIN)

    # Merge plugin translations. ``Translations.load`` returns a bare
    # NullTranslations (which cannot merge) when no catalog exists.
    for locale_dir, domain in _extra_locale_dirs:
        plugin_trans = Translations.load(str(locale_dir), [locale], domain)
        if not isinstance(plugin_trans, Translations):
            continue
        if isinstance(core_trans, Translations):
            core_trans.merge(plugin_trans)
        else:
            core_trans = plugin_trans

    _translations_cache[locale] = core_trans
    return core_trans


# ---------------------------------------------------------------------------
# Translation functions
# ---------------------------------------------------------------------------


def gettext(message: str) -> str:
    """Translate *message* using the currently active locale.

    Returns the original string when no catalog is loaded (English passthrough).
    """
    locale = get_locale()
    try:
        trans = _load_translations(locale)
        return trans.gettext(message)
    except _CATALOG_ERRORS:  # no readable catalog: English passthrough
        return message


def ngettext(singular: str, plural: str, n: int) -> str:
    """Translate singular/plural forms based on *n*.

    Returns the appropriate English form when no catalog is loaded.
    """
    locale = get_locale()
    try:
        trans = _load_translations(locale)
        return trans.ngettext(singular, plural, n)
    except _CATALOG_ERRORS:  # no readable catalog: English passthrough
        return singular if n == 1 else plural


def pgettext(context: str, message: str) -> str:
    """Translate *message* within *context* (``msgctxt``) in the active locale.

    The context keeps apart msgids whose wording is the same in English but
    whose translation depends on where they sit. Returns *message* when no
    catalog is loaded or the catalog has no entry for it.
    """
    locale = get_locale()
    try:
        trans = _load_translations(locale)
        return trans.pgettext(context, message)
    except _CATALOG_ERRORS:  # no readable catalog: English passthrough
        return message


# ---------------------------------------------------------------------------
# Locale-aware date formatting (Babel / CLDR)
# ---------------------------------------------------------------------------


def format_date(value: date | datetime, skeleton: str = "yMMMd", locale: str | None = None) -> str:
    """Format *value* with a CLDR skeleton in *locale* (default: the active locale).

    A skeleton names the fields to show, not their order, so each language
    gets its own order, month names and punctuation: ``"MMMd"`` is
    ``"Mar 28"`` in English and ``"28 มี.ค."`` in Thai. An aware datetime is
    rendered in its own timezone; convert it to the viewer's first.
    """
    from babel.dates import format_skeleton

    try:
        return format_skeleton(skeleton, value, locale=locale or get_locale())
    except LOCALE_ERRORS:
        return format_skeleton(skeleton, value, locale="en")


#: Durations from this many seconds up are shown as decimal hours (``12.5 h``), below as hours and minutes.
DURATION_DECIMAL_FROM_SECONDS = 10 * 3600


def format_duration(seconds: int | float, locale: str | None = None) -> str:
    """A measured duration for people: ``1 h 12 min`` under ten hours, ``12.5 h`` from ten hours up.

    Minutes are rounded to the nearest one; a duration above zero that rounds
    to none is ``< 1 min``. The units are translated (``gettext``) and the
    decimal hours use the locale's number format (default: the active locale).
    """
    from babel.numbers import format_decimal

    seconds = max(float(seconds), 0.0)
    if seconds >= DURATION_DECIMAL_FROM_SECONDS:
        try:
            hours = format_decimal(round(seconds / 3600, 1), format="#,##0.0", locale=locale or get_locale())
        except LOCALE_ERRORS:
            hours = f"{seconds / 3600:.1f}"
        return gettext("%(hours)s h") % {"hours": hours}
    minutes_total = int(seconds / 60 + 0.5)
    if minutes_total == 0:
        return gettext("0 min") if seconds == 0 else gettext("< 1 min")
    hours_part, minutes = divmod(minutes_total, 60)
    if not hours_part:
        return gettext("%(minutes)s min") % {"minutes": minutes}
    if not minutes:
        return gettext("%(hours)s h") % {"hours": hours_part}
    return gettext("%(hours)s h %(minutes)s min") % {"hours": hours_part, "minutes": minutes}


def format_datetime(value: datetime, locale: str | None = None) -> str:
    """Format *value* as a medium date plus a 24-hour time in *locale*.

    ``"Mar 28, 2026, 09:05"`` in English, ``"28 มี.ค. 2026 09:05 น."`` in Thai.
    """
    loc = locale or get_locale()
    return join_date_time(format_date(value, "yMMMd", loc), format_date(value, "Hm", loc), loc)


def join_date_time(date_part: str, time_part: str, locale: str | None = None) -> str:
    """A formatted date and time joined the way *locale* joins them (CLDR's medium date-time pattern).

    ``"Fri, Dec 11, 16:00"`` in English, ``"ศุกร์ 11 ธ.ค. 16:00"`` in Thai.
    """
    from babel.dates import get_datetime_format

    try:
        pattern = str(get_datetime_format("medium", locale=locale or get_locale()))
    except LOCALE_ERRORS:
        pattern = str(get_datetime_format("medium", locale="en"))
    return pattern.replace("'", "").replace("{1}", date_part).replace("{0}", time_part)


# ---------------------------------------------------------------------------
# LazyString — deferred translation proxy
# ---------------------------------------------------------------------------


class LazyString:
    """A string-like object that defers translation until evaluation.

    The message is translated via ``gettext()`` only when ``__str__()``
    is called, using the locale active at that point in time.

    This is essential for module-level constants that are defined at import
    time but need to be translated per-request.
    """

    __slots__ = ("_message", "_args", "_kwargs")

    def __init__(self, message: str, args: tuple = (), kwargs: dict[str, Any] | None = None) -> None:
        self._message = message
        self._args = args
        self._kwargs = kwargs or {}

    def __str__(self) -> str:
        translated = gettext(self._message)
        if self._args or self._kwargs:
            return translated.format(*self._args, **self._kwargs)
        return translated

    def __repr__(self) -> str:
        return f"LazyString({self._message!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return str(self) == other
        if isinstance(other, LazyString):
            return str(self) == str(other)
        return NotImplemented

    def __hash__(self) -> int:
        return hash(str(self))

    def __bool__(self) -> bool:
        return bool(str(self))

    def __len__(self) -> int:
        return len(str(self))

    def __contains__(self, item: str) -> bool:
        return item in str(self)

    def __add__(self, other: str) -> str:
        return str(self) + other

    def __radd__(self, other: str) -> str:
        return other + str(self)

    def __mod__(self, other: Any) -> str:
        return str(str(self) % other)

    def format(self, *args: Any, **kwargs: Any) -> str:
        """Format the translated string with the given arguments."""
        translated = gettext(self._message)
        return translated.format(*args, **kwargs)


def gettext_lazy(message: str) -> LazyString:
    """Return a ``LazyString`` that will be translated on evaluation."""
    return LazyString(message)


# ---------------------------------------------------------------------------
# Someone else's language and timezone (mail, notifications)
# ---------------------------------------------------------------------------


def instance_language() -> str:
    """The instance default language: the admin override, else ``DEFAULT_LANGUAGE``.

    Falls back to ``en`` when that language is not one the instance offers.
    """
    from specivo.core.config import get_settings
    from specivo.core.runtime_settings import get_default_language_override

    settings = get_settings()
    default = get_default_language_override() or settings.default_language
    return default if default in settings.available_languages else "en"


def recipient_language(language: object) -> str:
    """The language to write to someone in: their preference, else the instance default.

    A preference the instance does not offer (a removed catalog, a value from
    an import) falls back too, so a message is never rendered in a language
    without a catalog.
    """
    from specivo.core.config import get_settings

    if isinstance(language, str) and language in get_settings().available_languages:
        return language
    return instance_language()


@contextmanager
def recipient_locale(language: object) -> Iterator[str]:
    """Translate in the recipient's language (see ``recipient_language``) inside the block.

    Restores the locale that was active before, normally the request's, on
    the way out. Yields the language used.
    """
    previous = get_locale()
    chosen = recipient_language(language)
    activate(chosen)
    try:
        yield chosen
    finally:
        activate(previous)


def recipient_timezone(name: object) -> tzinfo:
    """The IANA timezone *name*, or UTC when it is missing or unknown."""
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except ValueError, KeyError, OSError:
            logger.debug("Unknown timezone %r, using UTC", name)
    return UTC


def format_datetime_for(value: datetime, timezone: object, locale: str | None = None) -> str:
    """*value* as ``format_datetime`` shows it, in *timezone*, followed by the zone's name.

    ``"Nov 6, 2026, 21:05 (Asia/Bangkok)"``; a naive *value* is taken as UTC.
    """
    zone = recipient_timezone(timezone)
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    local = aware.astimezone(zone)
    return f"{format_datetime(local, locale)} ({getattr(zone, 'key', 'UTC')})"
