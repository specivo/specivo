"""A small HTML tree for the calendar grid tests: find the cells by ``data-date`` and what is inside them.

Not a test module. Built on :class:`html.parser.HTMLParser` (no extra
dependency); ``<template>`` content is parsed like any element, so callers
that want the visible page skip it (:func:`cells` looks inside the grid only).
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


def daylist_template(html: str, day: str) -> Node | None:
    found = [n for n in parse(html).iter() if n.tag == "template" and n.attrs.get("data-sp-cal-daylist") == day]
    return found[0] if found else None


def item_refs(node: Node) -> list[str]:
    return [n.attrs.get("data-ref", "") for n in node.find_all(data_testid="cal-item")]


def day_refs(html: str, day: str) -> list[str]:
    """The refs of every item on *day* in a month (its day list, which "+N more" opens), not only the lanes shown."""
    listed = daylist_template(html, day)
    return item_refs(listed) if listed is not None else []
