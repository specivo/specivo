"""The compact text of a context pack: one line per item, its excerpt below it.

For agents (``specivo_context_pack(format="compact")``) and for the Context
panel's "Copy as text". Every name and title goes through *name* (whitespace
collapsed by default; the MCP tool passes ``specivo.mcp.untrusted.one_line``)
and every excerpt through *quote* (one indented line by default; the MCP tool
puts each in a content block).

Example::

    Context pack for ACME-12 Payment retries [New]
    Generated 2026-12-05T09:00:00+00:00 for alex; budget 4000, used 512 tokens (chars/4); AI level 0
    ## specs (2; 1 omitted)
    1. wiki:ACME/retry-policy Retry policy; typed_link:documented_by; confirmed; 96 tokens
       Retries back off exponentially ...
    ## gaps
    - glossary: concept_extraction_off
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

Quote = Callable[[str, str], list[str]]
Name = Callable[[str | None], str]


def flat(text: str | None) -> str:
    """*text* on one line: every run of whitespace, line breaks included, as one space."""
    return " ".join((text or "").split())


def indented(text: str, _label: str) -> list[str]:
    """Plain quoting: the excerpt on one indented line."""
    return [f"   {flat(text)}"] if text else []


def compact(pack: dict[str, Any], *, name: Name = flat, quote: Quote = indented) -> str:
    """The compact text of a pack's ``as_dict()``."""
    one_line = name
    subject = pack["subject"]
    status = f" [{one_line(subject['status'])}]" if subject.get("status") else ""
    lines = [
        f"Context pack for {one_line(subject['ref'])} {one_line(subject['title'])}{status}",
        (
            f"Generated {pack['generated_at']} for {one_line(pack['reader'])}; budget {pack['budget_tokens']}, "
            f"used {pack['used_tokens']} tokens ({pack['token_estimate']}); AI level {pack['ai_level']}"
        ),
    ]
    window = pack.get("window")
    if window:
        lines.append("Window: " + ", ".join(f"{bound} {value}" for bound, value in window.items()))
    for section in pack["sections"]:
        lines.extend(_section_lines(section, one_line, quote))
    if pack["gaps"]:
        lines.append("## gaps")
        for gap in pack["gaps"]:
            detail = f" ({gap['detail']})" if gap.get("detail") else ""
            lines.append(f"- {gap['section']}: {gap['code']}{detail}")
    if pack.get("truncated"):
        lines.append("(the neighbourhood was cut at its read limit)")
    return "\n".join(lines)


def _section_lines(section: dict[str, Any], one_line: Name, quote: Quote) -> list[str]:
    omitted = f"; {section['omitted']} omitted" if section["omitted"] else ""
    lines = [f"## {section['name']} ({len(section['items'])}{omitted})"]
    for index, item in enumerate(section["items"], start=1):
        status = f" [{one_line(item['status'])}]" if item.get("status") else ""
        why = ", ".join(one_line(reason) for reason in item["why"])
        lines.append(
            f"{index}. {one_line(item['ref'])} {one_line(item['title'])}{status}; {why}; {item['state']}; "
            f"{item['tokens']} tokens"
        )
        lines.extend(quote(item["excerpt"], f"excerpt {section['name']} {index}"))
    return lines
