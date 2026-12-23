"""How the meeting pages show what cites a transcript, and how issue and wiki pages show its quotes.

Formatting only, no reads (the reads are ``services.meeting_citations`` and
``services.passage_link_reads``):

- :func:`provenance_label`: who or what made a passage link, in words
  ("Linked by rule: issue key", "Linked by claude-code on behalf of Alex").
- :func:`span_dropped`: whether an edit widened a link to whole passages.
- :func:`selection_actions`: which of the selection toolbar's actions a
  reader is offered (each route checks again).
- :func:`quote_views`: the quotes of the Meetings block, each folded to
  :data:`QUOTE_SHORT_CHARS` code points with the rest behind "Show more".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from specivo.core.i18n import gettext as _
from specivo.services.passage_link_reads import cut_quote
from specivo.web.meeting_view import clock

if TYPE_CHECKING:
    from specivo.schemas.meeting import MeetingOut
    from specivo.schemas.passage_link import LinkProvenanceOut, MeetingQuoteOut, PassageLinkOut, QuotePartOut

#: The words a quote shows before "Show more".
QUOTE_SHORT_CHARS = 600
#: The words the Meetings block reads of each quote; past them the quote links to the meeting.
QUOTE_FULL_CHARS = 6000

#: Confirmation states of a link nobody made on purpose that a person may still confirm or reject.
PENDING = "unconfirmed"


def _name(person: object | None, fallback: str) -> str:
    name = getattr(person, "name", None)
    return str(name) if name else fallback


def _agent_maker(provenance: LinkProvenanceOut) -> str:
    agent = _name(provenance.created_by, _("an agent"))
    if provenance.on_behalf_of is not None:
        return _("Linked by %(agent)s on behalf of %(person)s") % {
            "agent": agent,
            "person": _name(provenance.on_behalf_of, _("someone")),
        }
    if provenance.acting == "autonomous":
        return _("Linked by %(agent)s, acting on its own") % {"agent": agent}
    return _("Linked by %(agent)s") % {"agent": agent}


def _maker(provenance: LinkProvenanceOut) -> str:
    """Who made the link, in words."""
    origin = provenance.origin
    if origin == "agent":
        return _agent_maker(provenance)
    if origin == "person":
        return _("Linked by %(person)s") % {"person": _name(provenance.created_by, _("someone"))}
    if origin == "rule":
        return _("Linked by rule: issue key") if provenance.detail == "issue_key" else _("Linked by rule")
    fixed = {"llm": _("Found by a language model"), "similarity": _("Found by similar wording")}
    return fixed.get(origin, _("Linked"))


def provenance_label(provenance: LinkProvenanceOut) -> str:
    """Who or what made a passage link, and whether a person confirmed or rejected it."""
    text = _maker(provenance)
    if provenance.confirmation == "confirmed" or provenance.confirmation == "agent_confirmed":
        by = provenance.confirmed_by
        return (
            f"{text} · " + _("confirmed by %(person)s") % {"person": _name(by, _("someone"))}
            if by is not None
            else f"{text} · " + _("confirmed")
        )
    if provenance.confirmation == PENDING:
        return f"{text} · " + _("not confirmed yet")
    if provenance.confirmation == "rejected":
        return f"{text} · " + _("rejected")
    return text


def span_dropped(link: PassageLinkOut) -> bool:
    """Whether a transcript edit, split or merge gave up an offset of the link's excerpt (it covers whole passages)."""
    return any(part.span_dropped_at is not None for part in link.parts)


def is_pending(provenance: LinkProvenanceOut) -> bool:
    """Whether a person may still confirm or reject the link (the rule or a model made it, nobody decided yet)."""
    return provenance.confirmation == PENDING


@dataclass(frozen=True, slots=True)
class SelectionActions:
    """The selection toolbar's actions a reader is offered (the routes check again)."""

    link: bool = False
    issue: bool = False
    decision: bool = False
    action_item: bool = False

    @property
    def any(self) -> bool:
        return self.link or self.issue or self.decision or self.action_item


def selection_actions(*, manage: bool, add_issues: bool, decide: bool) -> SelectionActions:
    """Link and action items need ``manage_meetings``, an issue ``add_issues``, a decision ``manage_decisions``."""
    return SelectionActions(link=manage, issue=add_issues, decision=decide, action_item=manage)


@dataclass(frozen=True, slots=True)
class Assignee:
    """Someone an action item can be for: a user participant (``u:12``) or an external one (``e:7``)."""

    value: str
    name: str


def action_assignees(out: MeetingOut) -> list[Assignee]:
    """The meeting's participants an action item can be assigned to (users the reader may list, and guests)."""
    people: list[Assignee] = []
    for participant in out.participants:
        if participant.user is not None and participant.user.id is not None:
            people.append(Assignee(f"u:{participant.user.id}", participant.user.name))
        elif participant.external is not None:
            people.append(Assignee(f"e:{participant.external.id}", participant.external.name))
    return people


# ---------------------------------------------------------------------------
# Quotes on an issue or a wiki page
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class QuoteLine:
    """One passage of a quote as the Meetings block shows it."""

    number: int
    speaker: str
    #: The speaker is shown where it changes.
    show_speaker: bool
    time: str
    text: str


@dataclass(frozen=True, slots=True)
class QuoteView:
    """One quote of the Meetings block: the short form, and the full one when the short form was cut."""

    quote: MeetingQuoteOut
    meeting_url: str
    short: list[list[QuoteLine]]
    full: list[list[QuoteLine]]
    folded: bool
    provenance: str

    @property
    def time(self) -> str:
        return clock(self.quote.start_ms)


def _fold(parts: list[QuotePartOut], limit: int) -> tuple[list[QuotePartOut], bool]:
    """*parts* cut to *limit* code points of words in reading order, and whether anything was left out."""
    left = limit
    out: list[QuotePartOut] = []
    folded = False
    for part in parts:
        if left <= 0:
            folded = True
            break
        passages = []
        for passage in part.passages:
            if left <= 0:
                folded = True
                break
            words, cut = cut_quote(passage.text, left)
            folded = folded or cut
            left -= len(words)
            passages.append(passage.model_copy(update={"text": words}))
        if passages:
            out.append(part.model_copy(update={"passages": passages}))
    return out, folded


def _lines(parts: list[QuotePartOut]) -> list[list[QuoteLine]]:
    previous: str | None = None
    out: list[list[QuoteLine]] = []
    for part in parts:
        lines = []
        for passage in part.passages:
            speaker = passage.speaker or ""
            lines.append(
                QuoteLine(
                    number=passage.number,
                    speaker=speaker,
                    show_speaker=bool(speaker) and speaker != previous,
                    time=clock(passage.start_ms),
                    text=passage.text,
                )
            )
            previous = speaker
        # The next part starts after a gap: its speaker is named again.
        previous = None
        out.append(lines)
    return out


def meeting_url_of(quote: MeetingQuoteOut) -> str:
    """The meeting page of a quote (``meeting:ACME/4#p12`` is ``/projects/ACME/meetings/4/``)."""
    key, _sep, rest = quote.meeting_ref.removeprefix("meeting:").partition("/")
    number = rest.split("#", 1)[0]
    return f"/projects/{key}/meetings/{number}/"


def quote_views(quotes: list[MeetingQuoteOut]) -> list[QuoteView]:
    """The Meetings block's quotes, each folded to :data:`QUOTE_SHORT_CHARS`."""
    views = []
    for quote in quotes:
        short, folded = _fold(quote.parts, QUOTE_SHORT_CHARS)
        views.append(
            QuoteView(
                quote=quote,
                meeting_url=meeting_url_of(quote),
                short=_lines(short),
                full=_lines(quote.parts) if folded else [],
                folded=folded,
                provenance=provenance_label(quote.provenance),
            )
        )
    return views
