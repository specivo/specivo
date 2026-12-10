"""Page-numbered pagination for the web UI.

Paginated web pages take one 1-based ``page`` parameter (``?page=3``) and,
where the reader can choose the page size, ``per_page``. Services keep
working with offset and limit; :class:`Paging` turns one into the other.

    paging: Paging = Depends(LIST_PAGING)
    rows, total = await service.list(db, offset=paging.offset, limit=paging.limit)

Pager links are built with :meth:`Paging.href`, which leaves ``page`` out on
the first page and ``per_page`` out when it is the default, so URLs stay
short. The ``pagination`` macro in ``components/macros.html`` renders the
pager from a :class:`Paging` and the total.

The REST API and the MCP tools keep ``offset``/``limit``: they are a contract
for programmatic clients, not something a reader sees in the address bar.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from fastapi import Query

#: Highest page number a URL may ask for; a bound on the offset a crafted URL can make the database skip.
MAX_PAGE = 100_000
#: Page sizes the pager's select offers unless a view names its own.
DEFAULT_SIZES: tuple[int, ...] = (10, 25, 50)


@dataclass(frozen=True, slots=True)
class Paging:
    """One page of a list: the page number, its size and how the page's links are written."""

    page: int = 1
    per_page: int = 25
    default_per_page: int = 25
    sizes: tuple[int, ...] = DEFAULT_SIZES

    @property
    def offset(self) -> int:
        """Rows to skip for this page."""
        return (self.page - 1) * self.per_page

    @property
    def limit(self) -> int:
        """Rows on this page."""
        return self.per_page

    def bounded(self, *, max_offset: int, max_per_page: int | None = None) -> Paging:
        """This page narrowed to at most *max_per_page* rows and an offset of at most *max_offset*.

        For views that clamp deep paging instead of refusing it: a hand-edited
        URL gets the last page the view serves, not an error.
        """
        size = min(self.per_page, max_per_page) if max_per_page else self.per_page
        page = min(self.page, max_offset // size + 1)
        return replace(self, page=page, per_page=size)

    def last_page(self, total: int) -> int:
        """The number of the last page for *total* rows (1 for an empty list)."""
        return max(1, (total + self.per_page - 1) // self.per_page)

    def past_end(self, total: int) -> bool:
        """True when this page lies after the last page of a non-empty list."""
        return total > 0 and self.offset >= total

    def first_row(self, total: int) -> int:
        """1-based number of the first row shown (0 when nothing is shown)."""
        return 0 if total == 0 or self.past_end(total) else self.offset + 1

    def last_row(self, total: int) -> int:
        """1-based number of the last row shown."""
        return min(self.offset + self.per_page, total)

    def params(self, page: int | None = None, per_page: int | None = None) -> list[tuple[str, str]]:
        """``page`` and ``per_page`` as query pairs, each left out when it has its default value."""
        page = self.page if page is None else page
        size = self.per_page if per_page is None else per_page
        pairs: list[tuple[str, str]] = []
        if page > 1:
            pairs.append(("page", str(page)))
        if size != self.default_per_page:
            pairs.append(("per_page", str(size)))
        return pairs

    def query(self, page: int | None = None, per_page: int | None = None) -> str:
        """:meth:`params` as an urlencoded query string (no ``?``)."""
        return urlencode(self.params(page, per_page))

    def href(self, base_url: str, query: str = "", page: int | None = None) -> str:
        """*base_url* with the other parameters (*query*, urlencoded, no ``?``) and the page's own."""
        parts = [p for p in (query, self.query(page)) if p]
        return f"{base_url}?{'&'.join(parts)}" if parts else base_url

    def size_base(self, base_url: str, query: str = "") -> str:
        """The URL the page-size select starts from: the other parameters, without ``page`` or ``per_page``."""
        return f"{base_url}?{query}" if query else base_url

    def page_numbers(self, total: int) -> list[int | None]:
        """Page numbers to link, with None where an ellipsis goes (first two, last two, two either side)."""
        last = self.last_page(total)
        out: list[int | None] = []
        for number in range(1, last + 1):
            if number <= 2 or number >= last - 1 or abs(number - self.page) <= 2:
                out.append(number)
            elif out and out[-1] is not None:
                out.append(None)
        return out


def page_params(default: int = 25, maximum: int = 100, sizes: Sequence[int] = DEFAULT_SIZES) -> Callable[..., Paging]:
    """A dependency reading ``page`` (1-based) and ``per_page`` (1 to *maximum*, default *default*).

    Out-of-range values are refused with 422 as for any other query
    parameter. A page past the end is not an error: the page renders its
    empty state and the pager links back to the last page.
    """
    size_options = tuple(sizes)

    def dependency(
        page: int = Query(1, ge=1, le=MAX_PAGE),
        per_page: int | None = Query(None, ge=1, le=maximum),
    ) -> Paging:
        return Paging(page=page, per_page=per_page or default, default_per_page=default, sizes=size_options)

    return dependency


def fixed_page_params(size: int) -> Callable[..., Paging]:
    """A dependency reading ``page`` (1-based) for a list whose page size the view fixes (no ``per_page``).

    For "load more" blocks whose next page is the following *size* rows.
    """

    def dependency(page: int = Query(1, ge=1, le=MAX_PAGE)) -> Paging:
        return Paging(page=page, per_page=size, default_per_page=size, sizes=(size,))

    return dependency


def _small_number(text: str) -> bool:
    """Whether *text* is a short run of ASCII digits (``"²".isdigit()`` is true, ``int("²")`` fails)."""
    return text.isascii() and text.isdecimal() and len(text) <= 7


def clamp_to_last(paging: Paging, total: int) -> Paging:
    """*paging* moved back to the last page when it lies past the end of *total* rows."""
    return replace(paging, page=paging.last_page(total)) if paging.past_end(total) else paging


def paging_from_text(
    page: str, per_page: str = "", *, default: int = 25, sizes: Sequence[int] = DEFAULT_SIZES
) -> Paging:
    """A :class:`Paging` from raw text, for views that never refuse a request over a bad value.

    Anything that is not a page number in range is page 1; a size outside
    *sizes* is *default*.
    """
    number = int(page) if _small_number(page) and 0 < int(page) <= MAX_PAGE else 1
    size = int(per_page) if _small_number(per_page) and int(per_page) in sizes else default
    return Paging(page=number, per_page=size, default_per_page=default, sizes=tuple(sizes))


def first_page(default: int = 25, sizes: Sequence[int] = DEFAULT_SIZES) -> Paging:
    """Page one at the default size: what a view renders after a form post, with no paging in the URL."""
    return Paging(page=1, per_page=default, default_per_page=default, sizes=tuple(sizes))


#: Admin and settings tables: 50 rows a page, 25 / 50 / 100 offered, up to 500 by URL.
TABLE_PER_PAGE = 50
TABLE_SIZES: tuple[int, ...] = (25, 50, 100)
TABLE_PAGING = page_params(default=TABLE_PER_PAGE, maximum=500, sizes=TABLE_SIZES)


def table_first_page() -> Paging:
    """Page one of an admin table (:data:`TABLE_PAGING`)."""
    return first_page(TABLE_PER_PAGE, TABLE_SIZES)


#: Ordinary lists (issues, time entries, search, AI usage): 25 rows a page, up to 100 by URL.
LIST_PAGING = page_params(default=25, maximum=100)
