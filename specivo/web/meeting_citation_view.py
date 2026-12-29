"""How the meeting pages show what cites a transcript.

Formatting only, no reads (the reads are ``services.meeting_citations``):

- :func:`provenance_label`: who or what made a passage link, in words
  ("Linked by rule: issue key", "Linked by claude-code on behalf of Alex").
- :func:`span_dropped`: whether an edit widened a link to whole passages.
- :func:`selection_actions`: which of the selection toolbar's actions a
  reader is offered (each route checks again).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.schemas.meeting import MeetingOut
    from specivo.schemas.passage_link import LinkProvenanceOut, PassageLinkOut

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
