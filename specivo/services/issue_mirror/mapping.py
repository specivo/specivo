"""What the rules of a repository make of a forge issue. Pure: no database, no text kept.

**Who decides what.** The rules are written by a project manager, the values
they match by people on the forge. A value there can only pick one of the
targets the manager named; no text of the forge ever becomes a target, and
nothing here can change who sees an issue. Each question has one function:

- :func:`filtered`: whether an issue gets a Specivo issue at all;
- :func:`decide`: which rule, if any, sets which field;
- :func:`one_change`: what an event about one name says when its list cannot
  be trusted to be the newest;
- :func:`changed_sources`: which of the forge's fields an event changed, so a
  field is only set again when what its rules read has changed. Saving other
  rules therefore rewrites nothing.

Two more questions need more than the rules, and are answered once as well:
whether a target can be used now (:func:`.targets.refusals`), and whether the
mirror or the team owns a field (:func:`.applied.may_replace`, and
:func:`.applied.tag_changes` for tags).

A :class:`Picture` is what is known of the forge issue. It holds fingerprints
of names (:func:`name_key`), not names: the same rules can be run on an
event and on what the link remembers (``applied.seen``), which is how "Try
with an issue" works without asking the forge.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass, fields
from typing import Any

from specivo.hooks.providers import ForgeIssueEvent
from specivo.schemas.repository import MIRROR_STATES, IssueMirrorFilters, IssueMirrorRule, IssueMirrorSettings

TRACKER, PRIORITY, STATUS, ASSIGNEE, VERSION, TAG = "tracker", "priority", "status", "assignee", "version", "tag"

LABELS, TYPE, MILESTONE, ASSIGNEES, PRIORITY_FIELD, STATE = (
    "labels",
    "type",
    "milestone",
    "assignees",
    "priority",
    "state",
)
PARTS = (LABELS, TYPE, MILESTONE, ASSIGNEES, PRIORITY_FIELD, STATE)
#: The names a part is given one by one at most; a payload's own list holds no more either.
_NAMES_MAX = 100
#: The part of a picture each kind of rule reads.
_READS = {"label": LABELS, "type": TYPE, "state": STATE, "assignee": ASSIGNEES, "priority": PRIORITY_FIELD}
#: The more specific source wins for a field two kinds of rule can set; then the order of the rules counts.
_BEFORE_LABELS = ("type", "priority")

FILTERED_BOT = "bot"
FILTERED_LABEL_MISSING = "label_missing"
FILTERED_LABEL_EXCLUDED = "label_excluded"
FILTERED_LABELS_UNKNOWN = "labels_unknown"


def name_key(name: str) -> str:
    """The fingerprint names are compared by: without regard to case, outer space and Unicode form."""
    plain = unicodedata.normalize("NFC", unicodedata.normalize("NFC", name.strip()).casefold())
    return hashlib.sha256(plain.encode("utf-8", "surrogatepass")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class Picture:
    """What is known of a forge issue, as fingerprints: None for not known, empty for "has none"."""

    labels: frozenset[str] | None = None
    type: frozenset[str] | None = None
    milestone: frozenset[str] | None = None
    assignees: frozenset[str] | None = None
    priority: frozenset[str] | None = None
    state: frozenset[str] | None = None

    def known(self) -> dict[str, frozenset[str]]:
        values = {field.name: getattr(self, field.name) for field in fields(self)}
        return {name: value for name, value in values.items() if value is not None}

    def with_newer(self, newer: Mapping[str, frozenset[str]]) -> Picture:
        """This picture with the parts *newer* says something about replaced."""
        return Picture(**{**self.known(), **newer})

    def stored(self) -> dict[str, list[str]]:
        """The picture as ``applied.seen`` keeps it."""
        return {name: sorted(value) for name, value in self.known().items()}

    @classmethod
    def load(cls, stored: Any) -> Picture:
        """The picture :meth:`stored` made; what does not read as one is not known."""
        known = stored if isinstance(stored, dict) else {}
        parts = {field.name: known.get(field.name) for field in fields(cls)}
        return cls(**{name: frozenset(map(str, value)) for name, value in parts.items() if isinstance(value, list)})


def _keys(names: Iterable[str] | None) -> frozenset[str] | None:
    return None if names is None else frozenset(name_key(name) for name in names if name.strip())


def _one(name: str | None) -> frozenset[str] | None:
    return None if name is None else _keys((name,))


def state_value(state: str | None, reason: str | None, *, reopened: bool) -> str | None:
    """The state as a ``state`` rule names it: empty for an open issue, or one closed for no known reason."""
    if state == "closed":
        return reason if reason in MIRROR_STATES and reason != "reopened" else ""
    if state == "open":
        return "reopened" if reopened else ""
    return None


def picture_of(event: ForgeIssueEvent, *, reopened: bool = False) -> Picture:
    """What *event* says of its issue; *reopened*: it was closed before."""
    return Picture(
        labels=_keys(event.labels),
        type=_one(event.type_name),
        milestone=_one(event.milestone),
        assignees=_keys(event.assignees),
        priority=_one(event.priority),
        state=_one(state_value(event.state, event.state_reason, reopened=reopened)),
    )


def filtered(filters: IssueMirrorFilters, labels: frozenset[str] | None, *, is_bot: bool) -> str | None:
    """Why the forge issue gets no Specivo issue (``FILTERED_*``); None when it gets one.

    An excluded label wins over a wanted one. While a filter asks for labels
    and they are not known, the issue stays out.
    """
    if filters.skip_bots and is_bot:
        return FILTERED_BOT
    wanted, unwanted = _keys(filters.with_labels), _keys(filters.without_labels)
    if not wanted and not unwanted:
        return None
    if labels is None:
        return FILTERED_LABELS_UNKNOWN
    if unwanted and unwanted & labels:
        return FILTERED_LABEL_EXCLUDED
    return FILTERED_LABEL_MISSING if wanted and not wanted & labels else None


def matches(rule: IssueMirrorRule, picture: Picture) -> bool | None:
    """Whether the forge issue has the rule's value; None while that part of it is not known."""
    has: frozenset[str] | None = getattr(picture, _READS[rule.source])
    return None if has is None else name_key(rule.value) in has


@dataclass(frozen=True, slots=True)
class Decisions:
    """Which rule sets what, by its place in the list.

    ``fields`` has a key for every field some rule may set: the rule that sets
    it, or None when none matches and the field gets its default. A field
    without rules is not in it and is nobody's business here. ``tags`` maps a
    tag to the first rule that adds it. ``milestone``: the version goes by the
    issue's milestone.
    """

    fields: dict[str, int | None]
    tags: dict[int, int]
    milestone: bool


def decide(block: IssueMirrorSettings, picture: Picture) -> Decisions:
    """The rule that decides each field, the first that matches; every matching tag rule adds its tag.

    A type wins over a label for the tracker, the Priority field over a label
    for the priority, wherever the rules stand.
    """
    chosen: dict[str, int | None] = {}
    tags: dict[int, int] = {}
    order = sorted(range(len(block.rules)), key=lambda index: block.rules[index].source not in _BEFORE_LABELS)
    for index in order:
        rule = block.rules[index]
        hit = matches(rule, picture) is True
        if rule.target == TAG:
            if hit:
                tags.setdefault(rule.target_id, index)
            continue
        if hit and chosen.get(rule.target) is None:
            chosen[rule.target] = index
        else:
            chosen.setdefault(rule.target, None)
    return Decisions(chosen, tags, block.milestones)


def reads(block: IssueMirrorSettings, target: str) -> frozenset[str]:
    """The parts of a picture that decide *target*."""
    if target == VERSION:
        return frozenset({MILESTONE}) if block.milestones else frozenset()
    return frozenset(_READS[rule.source] for rule in block.rules if rule.target == target)


def unsure(block: IssueMirrorSettings, picture: Picture, decided: Decisions) -> set[str]:
    """What the parts of *picture* that are not known could still change: a value given for it is a guess."""
    unknown = set(PARTS) - picture.known().keys()
    open_targets = {
        target for target in (TRACKER, PRIORITY, STATUS, ASSIGNEE, VERSION, TAG) if reads(block, target) & unknown
    }
    # The source that wins over labels has decided: no label can change that.
    settled = {
        target
        for target, index in decided.fields.items()
        if index is not None and block.rules[index].source in _BEFORE_LABELS
    }
    return open_targets - settled


def one_change(part: str, before: frozenset[str], name: str, *, removed: bool) -> frozenset[str]:
    """The *part* of a picture after *name* alone was added to it or *removed*.

    Two events of the same second cannot be ordered, and each carries the list
    as it was at its own time. What they add or take away can be put together
    in any order, except for one name added and removed within the second.
    """
    key = frozenset({name_key(name)})
    if removed:
        return before - key
    if part not in (LABELS, ASSIGNEES):
        return key
    return before | key if len(before) < _NAMES_MAX else before


def changed_sources(seen: Picture, now: Picture, *, named: Set[str], only_named: bool) -> dict[str, frozenset[str]]:
    """The parts of *now* that are news: the fields that read them are decided again.

    *seen* is what the link remembers, *named* the parts the event is about.
    Another part never seen before is only remembered: its value may be older
    than the rules. With *only_named* (an event of the second the last one was
    from) nothing but the named parts counts.
    """
    before = seen.known()
    return {
        name: value
        for name, value in now.known().items()
        if value != before.get(name) and (name in named or (name in before and not only_named))
    }
