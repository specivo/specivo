"""``specivo.web.pagination``: page numbers in, offset and limit out, short pager links."""

from __future__ import annotations

import pytest

from specivo.web.pagination import Paging, first_page, fixed_page_params, paging_from_text

pytestmark = pytest.mark.unit


def test_offset_and_limit_follow_the_page() -> None:
    paging = Paging(page=3, per_page=25)
    assert (paging.offset, paging.limit) == (50, 25)
    assert Paging().offset == 0


@pytest.mark.parametrize(("total", "last"), [(0, 1), (1, 1), (25, 1), (26, 2), (250, 10)])
def test_last_page(total: int, last: int) -> None:
    assert Paging(per_page=25).last_page(total) == last


def test_a_page_past_the_end_of_a_non_empty_list() -> None:
    assert Paging(page=3, per_page=25).past_end(50)
    assert not Paging(page=2, per_page=25).past_end(50)
    # An empty list has no end to be past: it shows its ordinary empty state.
    assert not Paging(page=4, per_page=25).past_end(0)


def test_rows_shown() -> None:
    paging = Paging(page=2, per_page=10)
    assert (paging.first_row(15), paging.last_row(15)) == (11, 15)
    assert Paging(page=9, per_page=10).first_row(15) == 0


def test_links_leave_defaults_out() -> None:
    paging = Paging(page=2, per_page=25, default_per_page=25)
    assert paging.href("/x/", "status=all", 1) == "/x/?status=all"
    assert paging.href("/x/", "", 1) == "/x/"
    assert paging.href("/x/", "status=all", 3) == "/x/?status=all&page=3"
    bigger = Paging(page=1, per_page=50, default_per_page=25)
    assert bigger.href("/x/", "", 2) == "/x/?page=2&per_page=50"
    assert bigger.size_base("/x/", "q=a") == "/x/?q=a"


def test_page_numbers_with_ellipses() -> None:
    assert Paging(page=1, per_page=10).page_numbers(30) == [1, 2, 3]
    assert Paging(page=10, per_page=10).page_numbers(200) == [1, 2, None, 8, 9, 10, 11, 12, None, 19, 20]


def test_bounded_clamps_size_and_depth() -> None:
    paging = Paging(page=1000, per_page=100).bounded(max_offset=500, max_per_page=25)
    assert paging.per_page == 25
    assert paging.offset <= 500
    assert Paging(page=2, per_page=25).bounded(max_offset=1000).page == 2


@pytest.mark.parametrize(
    ("page", "per_page", "expected"),
    [
        ("", "", (1, 20)),
        ("3", "50", (3, 50)),
        ("0", "7", (1, 20)),
        ("x", "50", (1, 50)),
        ("999999999", "", (1, 20)),
        ("²", "²", (1, 20)),
        ("9" * 5000, "9" * 5000, (1, 20)),
    ],
)
def test_paging_from_text_never_refuses(page: str, per_page: str, expected: tuple[int, int]) -> None:
    paging = paging_from_text(page, per_page, default=20, sizes=(20, 50))
    assert (paging.page, paging.per_page) == expected


def test_first_page() -> None:
    assert first_page(50, (25, 50)) == Paging(page=1, per_page=50, default_per_page=50, sizes=(25, 50))


def test_fixed_page_params_take_only_a_page() -> None:
    paging = fixed_page_params(20)(page=3)
    assert (paging.offset, paging.limit) == (40, 20)
    # The size is the view's: links carry the page alone.
    assert paging.href("/x/", page=4) == "/x/?page=4"
    assert paging.href("/x/", "q=a", page=1) == "/x/?q=a"
