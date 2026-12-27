"""The fields and tags rules set on an issue that is mirrored already, when the forge issue changes.

:func:`news` compares the event with what the link remembers of the forge
issue (``applied.seen``) and says what the rules give the fields that read a
changed part. Everything else about a change (whether the event counts at
all, who owns a field, the write) is the business of :mod:`.updates`.
"""

from __future__ import annotations

from dataclasses import replace

from specivo.hooks.providers import ForgeIssueEvent
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import intake, mapping, notes, targets
from specivo.services.issue_mirror.settings import mirror_settings
from specivo.services.issue_mirror.work import MirrorWork, git_and_project
from specivo.services.tag_service import TagService


async def news(work: MirrorWork, link: MirroredIssue, *, same_second: bool, state_changed: bool) -> targets.Values:
    """What the event at hand gives the issue's mapped fields; the link remembers what it says.

    *same_second*: the event is as old as the last one, so only what its
    action names counts. *state_changed*: the issue was closed or reopened
    since. The payload of a transfer says nothing about the other parts: the
    issue is on its way out, and they may have been taken off already.
    The link also forgets the forge's value of a field that no rule decides
    any more, so the issue does not differ in it.
    """
    event = work.event
    block = mirror_settings(work.integration)
    if block is None:  # pragma: no cover - a delivery is only processed with a block
        return targets.NOTHING
    now = mapping.picture_of(event, reopened=state_changed and event.state == notes.STATE_OPEN)
    if event.action == intake.ACTION_TRANSFERRED:
        now = mapping.Picture(state=now.state)
    named = {intake.FIELD_ACTIONS[event.action]} if event.action in intake.FIELD_ACTIONS else set()
    if state_changed:
        named.add(mapping.STATE)
    else:
        now = replace(now, state=None)
    seen = mapping.Picture.load((link.applied or {}).get(mirror_applied.SEEN))
    if same_second:
        now = _one_change(event, seen, now)
    changed = mapping.changed_sources(seen, now, named=named, only_named=same_second)
    heard = {name: value for name, value in now.known().items() if name in named or not same_second}
    picture = seen.with_newer(heard)
    if picture != seen:
        link.applied = {**(link.applied or {}), mirror_applied.SEEN: picture.stored()}
    wanted = {
        target for target in (*mirror_applied.MAPPED, mapping.TAG) if mapping.reads(block, target) & changed.keys()
    }
    values = targets.NOTHING
    if wanted:
        git, project = await git_and_project(work.session, work.integration)
        values = await targets.resolve(work.session, project, block, picture, git, wanted=wanted)
    undecided = {name for name in mirror_applied.MAPPED if not mapping.reads(block, name)}
    if state_changed and mapping.STATUS not in values.by_rule:
        undecided.add(mapping.STATUS)
    _forget(link, undecided)
    return values


def _one_change(event: ForgeIssueEvent, seen: mapping.Picture, now: mapping.Picture) -> mapping.Picture:
    """*now*, with the part the event is about made of what is known and the one name it adds or takes away."""
    part = intake.FIELD_ACTIONS.get(event.action)
    if part is None or event.changed_name is None or part not in seen.known():
        return now
    removed = event.action in intake.REMOVING_ACTIONS
    return now.with_newer({part: mapping.one_change(part, seen.known()[part], event.changed_name, removed=removed)})


def _forget(link: MirroredIssue, names: set[str]) -> None:
    """Drop the forge's value of the fields *names*: it has none for them now."""
    latest = (link.applied or {}).get(mirror_applied.LATEST) or {}
    if names & latest.keys():
        left = {name: value for name, value in latest.items() if name not in names}
        link.applied = {**(link.applied or {}), mirror_applied.LATEST: left}


async def follow_tags(work: MirrorWork, link: MirroredIssue, issue: Issue, wanted: frozenset[int]) -> bool:
    """Give *issue* the tags *wanted* by the rules, and take back those the mirror gave; whether any changed."""
    given = {int(tag_id) for tag_id in (link.applied or {}).get(mirror_applied.TAGS) or ()}
    if not wanted and not given:
        return False
    service = TagService()
    present = {tag.id for tag in await service.tags_for_issue(work.session, issue.id)}
    changes = mirror_applied.tag_changes(wanted=wanted, given=given, present=present)
    if changes.add or changes.remove:
        git, project = await git_and_project(work.session, work.integration)
        await service.change_issue_tags(work.session, project, issue.id, changes.add, changes.remove, git)
    if changes.given != given:
        link.applied = {**(link.applied or {}), mirror_applied.TAGS: sorted(changes.given)}
    return bool(changes.add or changes.remove)
