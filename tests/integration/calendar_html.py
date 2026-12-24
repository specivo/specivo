"""A small HTML tree for the calendar grid tests: find the cells by ``data-date`` and what is inside them.

Not a test module. Built on :class:`html.parser.HTMLParser` (no extra
dependency). A grid page does not carry each day's list: the day popover asks
the day's URL with :data:`POPOVER_HEADERS` and gets it alone (:func:`day_list`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


@dataclass
class Node:
    tag: str
    attrs: dict[str, str]
    children: list[Node] = field(default_factory=list)
    text: list[str] = field(default_factory=list)

    def iter(self):
        yield self
        for child in self.children:
            yield from child.iter()

    def find_all(self, **attrs: str) -> list[Node]:
        return [node for node in self.iter() if all(node.attrs.get(k.replace("_", "-")) == v for k, v in attrs.items())]

    def has_class(self, name: str) -> bool:
        return name in self.attrs.get("class", "").split()

    def all_text(self) -> str:
        return " ".join(part for node in self.iter() for part in node.text).strip()


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("root", {})
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {key: value or "" for key, value in attrs})
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.stack[-1].text.append(data.strip())


def parse(html: str) -> Node:
    builder = _Builder()
    builder.feed(html)
    return builder.root


def cells(html: str) -> dict[str, Node]:
    """The grid's day cells (month gridcells or week columns) by ISO date."""
    return {node.attrs["data-date"]: node for node in parse(html).find_all(data_testid="cal-cell")}


def bars(cell: Node) -> list[Node]:
    return cell.find_all(data_testid="cal-bar")


def bar_refs(cell: Node) -> list[str]:
    return [bar.attrs.get("data-ref", "") for bar in bars(cell)]


def heads(html: str, ref_or_kind: str) -> list[tuple[str, str]]:
    """(date, span class) of each cell where a bar of *ref_or_kind* starts its row's part (it carries the title)."""
    out = []
    for day, cell in cells(html).items():
        for bar in bars(cell):
            if "data-head" in bar.attrs and ref_or_kind in (bar.attrs.get("data-ref"), bar.attrs.get("data-kind")):
                span = next((c for c in bar.attrs["class"].split() if c.startswith("sp-cal-span-")), "")
                out.append((day, span))
    return sorted(out)


#: The headers of the grids' day popover request: the answer is that day's list alone (``_daylist.html``).
POPOVER_HEADERS = {"HX-Request": "true", "HX-Target": "sp-cal-pop-body"}


def day_list(html: str, day: str) -> Node | None:
    """The day list of *day* in an answer (the popover's partial, or the list under a grid), if it is there."""
    found = parse(html).find_all(data_testid="cal-daylist", data_date=day)
    return found[0] if found else None


def item_refs(node: Node) -> list[str]:
    return [n.attrs.get("data-ref", "") for n in node.find_all(data_testid="cal-item")]


def busy_days(html: str) -> list[str]:
    """The days of a grid page that have items (``data-count`` above 0): the ones whose popover lists something."""
    return [day for day, cell in cells(html).items() if cell.attrs.get("data-count", "0") != "0"]


def grid_templates(html: str) -> list[Node]:
    """The ``<template>`` elements inside the month or week (there should be none: no per-day copies)."""
    views = parse(html).find_all(data_testid="cal-month") + parse(html).find_all(data_testid="cal-week")
    return [node for view in views for node in view.iter() if node.tag == "template"]
