"""The burst rule: sequences of messages to requests, and each change of state. No database."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from specivo.conversations.models.request import ANSWERED, DISMISSED, LINKED, OPEN, Request
from specivo.conversations.ports import RequestRules
from specivo.conversations.services import request_bursts as bursts
from specivo.conversations.services.request_bursts import Message

START = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
RULES = RequestRules(
    every_client_message=True,
    requires_issue=False,
    reaction_answers=True,
    gap=timedelta(hours=4),
    issue_gap=timedelta(hours=24),
)


def at(minute: int) -> datetime:
    return START + timedelta(minutes=minute)


def said(text: str) -> tuple[Message, bool]:
    """``c1@5/t2>3``: client message 1, sent at minute 5 in thread 2, a reply to 3; ``s``: staff."""
    who, rest = text[0], text[1:]
    rest, _, reply = rest.partition(">")
    rest, _, thread = rest.partition("/t")
    number, _, minute = rest.partition("@")
    message = Message(
        int(number), at(int(minute or number)), int(thread) if thread else None, 1, int(reply) if reply else None
    )
    return message, who == "s"


def run(*batches: str, may_open: bool = True, requests: list[Request] | None = None) -> list[Request]:
    """The requests after *batches*, each a line of messages in any order, as the tracking feeds them."""
    requests = [] if requests is None else requests
    everything: dict[int, tuple[Message, bool]] = {}
    for batch in batches:
        new = [said(word) for word in batch.split()]
        everything |= {message.number: (message, staff) for message, staff in new}
        answers = sorted((m for m, staff in everything.values() if staff), key=lambda m: m.place)
        for message, staff in sorted(new, key=lambda one: one[0].place):
            if staff:
                target = everything.get(message.reply_to or 0)
                bursts.take_staff(requests, message, target[0] if target and not target[1] else None, RULES)
            else:
                bursts.take_client(requests, message, answers, RULES, may_open=may_open)
    return requests


def shown(requests: Sequence[Request]) -> list[str]:
    """``1-3 open``, ``1-3 answered 4``, by the first message's time."""
    rows = sorted(requests, key=bursts.first_place)
    return [
        " ".join(str(part) for part in (f"{r.first_number}-{r.last_number}", r.status, r.answered_number) if part)
        for r in rows
    ]


@pytest.mark.parametrize(
    ("batches", "expected"),
    [
        (["c1"], ["1-1 open"]),
        (["c1", "c2", "c3"], ["1-3 open"]),
        (["c1 c2 c3"], ["1-3 open"]),
        (["s1"], []),
        (["c1 c2", "s3"], ["1-2 answered 3"]),
        (["c1 c2", "s3", "s4"], ["1-2 answered 3"]),
        (["c1 c2 s3 c4 c5"], ["1-2 answered 3", "4-5 open"]),
        (["c1", "s2", "c3 c4", "s5"], ["1-1 answered 2", "3-4 answered 5"]),
        (["c1", "c2 s3 c4"], ["1-2 answered 3", "4-4 open"]),
        # Threads.
        (["c1/t1 c2/t2 c3"], ["1-1 open", "2-2 open", "3-3 open"]),
        (["c1/t1 c2/t1", "s3/t2"], ["1-2 open"]),
        (["c1/t1", "s2"], ["1-1 open"]),
        (["c1/t1 c2/t1", "s3>2"], ["1-2 answered 3"]),
        (["c1/t1", "s2/t2>1"], ["1-1 answered 2"]),
        (["c1/t1 c2/t1 s3/t2>1"], ["1-2 answered 3"]),
        (["c1@1/t1", "s3@3/t2>1", "c2@2/t1"], ["1-2 answered 3"]),
        (["c1@1", "s5@5", "s3@3", "c2@2"], ["1-2 answered 5"]),
        # Late messages.
        (["c1@1 c3@3", "c2@2"], ["1-3 open"]),
        (["c2@2 s3@3", "c1@1"], ["1-2 answered 3"]),
        (["c1@1 s3@3", "c2@2"], ["1-2 answered 3"]),
        (["c1@1 s5@5 c6@6", "c4@4"], ["1-4 answered 5", "6-6 open"]),
        (["s5@5", "c1@1"], ["1-1 answered 5"]),
        (["c1@1 c3@3", "s2@2"], ["1-3 open"]),
        (["c1@1 c4@4", "s2@2", "s5@5"], ["1-4 answered 5"]),
        # Sent in the same second: the numbers decide.
        (["c1@1 s2@1"], ["1-1 answered 2"]),
        (["s1@1 c2@1"], ["2-2 open"]),
    ],
)
def test_messages_become_requests(batches: list[str], expected: list[str]) -> None:
    assert shown(run(*batches)) == expected


def test_marked_only_opens_nothing_but_extends_and_answers_what_was_marked() -> None:
    assert run("c1 c2", may_open=False) == []
    marked = [bursts.open_from(said("c1")[0], RULES)]
    assert shown(run("c2", "c3", "s4", "c5", may_open=False, requests=marked)) == ["1-3 answered 4"]


def test_the_gap_counts_from_the_first_message_and_the_longer_one_once_answered() -> None:
    [request] = run("c1 c2")
    assert (request.waiting_since, request.due_at) == (at(1), at(1) + RULES.gap)
    bursts.answer(request, at(3), 3, RULES)
    assert (request.status, request.due_at) == (ANSWERED, at(1) + RULES.issue_gap)


def test_a_reopened_request_waits_from_then_on() -> None:
    [request] = run("c1", "s2")
    request.reminder_level, request.reminded_at = 2, at(2)
    now = at(600)
    bursts.reopen(request, now, RULES)
    assert (request.status, request.due_at, request.answered_at) == (OPEN, now + RULES.gap, None)
    # ``reminded_at`` stays until ``settle`` has closed what people were told.
    assert (request.answered_number, request.reminder_level, request.reminded_at) == (None, 0, at(2))
    # An answer sent before that is not one; a later one is.
    run("s3@3", requests=[request])
    assert request.status == OPEN
    run("s4@700", requests=[request])
    assert (request.status, request.answered_number) == (ANSWERED, 4)


def test_a_reopened_request_does_not_grow_over_a_later_one() -> None:
    requests = run("c1", "s2", "c3", "s4")
    bursts.reopen(requests[0], at(5), RULES)
    assert shown(run("c6", requests=requests)) == ["1-1 open", "3-3 answered 4", "6-6 open"]


def test_a_late_message_joins_the_burst_a_reaction_answered() -> None:
    [request] = run("c1@1")
    assert bursts.take_reaction(request, said("c1")[0], at(3), RULES)
    run("c2@2", requests=[request])
    assert (request.last_number, request.status) == (2, ANSWERED)


def test_an_issue_and_its_removal() -> None:
    [request] = run("c1 c2")
    bursts.link(request, 7)
    assert (request.status, request.issue_id) == (LINKED, 7)
    bursts.unlink(request, at(3), RULES)
    assert (request.status, request.issue_id) == (OPEN, None)
    bursts.link(request, 7)
    run("s3", requests=[request])
    assert (request.status, request.answered_number) == (LINKED, 3)
    bursts.unlink(request, at(4), RULES)
    assert request.status == ANSWERED


def test_a_new_message_leaves_a_linked_and_a_dismissed_request_alone() -> None:
    for close in (lambda r: bursts.link(r, 7), lambda r: bursts.dismiss(r, "spam", 3)):
        [request] = run("c1")
        close(request)
        status = request.status
        assert shown(run("c2", requests=[request])) == [f"1-1 {status}", "2-2 open"]


def test_dismissed_and_reopened() -> None:
    [request] = run("c1")
    bursts.dismiss(request, "Said thanks", 3)
    assert (request.status, request.dismiss_reason, request.dismissed_by_id) == (DISMISSED, "Said thanks", 3)
    run("s2", requests=[request])
    assert request.answered_at is None
    bursts.reopen(request, at(5), RULES)
    assert (request.status, request.dismiss_reason, request.dismissed_by_id) == (OPEN, None, None)


@pytest.mark.parametrize(("minute", "answers"), [(1, False), (2, True), (9, True)])
def test_a_reaction_answers_once_the_burst_is_over(minute: int, answers: bool) -> None:
    [request] = run("c1 c2")
    assert bursts.take_reaction(request, said("c1")[0], at(minute), RULES) is answers
    assert (request.status, request.answered_number) == (ANSWERED if answers else OPEN, None)
    assert not bursts.take_reaction(request, said("c1/t4")[0], at(20), RULES)


def test_a_deleted_message_leaves_the_burst() -> None:
    [request] = run("c1 c2 c3")
    assert bursts.shrink(request, [said("c2")[0], said("c3")[0]], RULES, at(9))
    assert (request.first_number, request.opened_at, request.due_at) == (2, at(2), at(2) + RULES.gap)
    assert bursts.shrink(request, [said("c2")[0]], RULES, at(9))
    assert (request.first_number, request.last_number, request.last_at) == (2, 2, at(2))
    assert not bursts.shrink(request, [said("c2")[0]], RULES, at(9))
