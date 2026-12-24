"""The issue-key rule's task arguments: who changed the transcript and the keys they wrote, as JSON."""

from __future__ import annotations

import uuid

from specivo.services.passage_link_actor import RuleActor
from specivo.services.passage_link_hooks import RuleRun, _merged, _task_args, grants_from_json, grants_json
from specivo.services.passage_link_rules import MAX_GRANTED_KEYS, introduced_keys

A = uuid.UUID("01900000-0000-7000-8000-000000000001")
B = uuid.UUID("01900000-0000-7000-8000-000000000002")


def test_an_actor_round_trips_and_a_malformed_one_is_no_actor() -> None:
    actor = RuleActor(5, 9, 12)
    assert RuleActor.from_json(actor.to_json()) == actor
    for bad in (None, [], {}, {"user_id": None}, {"user_id": "5"}, {"user_id": True}, {"user_id": 5, "person_id": -1}):
        assert RuleActor.from_json(bad) is None


def test_grants_round_trip_and_bad_entries_grant_nothing() -> None:
    grants = ((A, ("ACME-1", "OPS-2")), (B, ("OPS-3",)))
    assert grants_from_json(grants_json(grants)) == grants
    assert grants_from_json([["not-a-uuid", ["OPS-1"]], [str(A)], [str(B), "OPS-1"], "x"]) == ()
    assert grants_from_json(None) == ()


def test_introduced_keys_are_the_keys_a_text_change_adds() -> None:
    written = [(A, "OPS-1 is done.", "OPS-1 and OPS-2 are done."), (B, "", "ACME-4 today."), (A, "OPS-5", "OPS-5")]
    assert introduced_keys(written) == ((A, ("OPS-2",)), (B, ("ACME-4",)))
    many = " ".join(f"OPS-{n}" for n in range(1, 41))
    assert sum(len(keys) for _pid, keys in introduced_keys([(uuid.uuid4(), "", many)] * 100)) == MAX_GRANTED_KEYS


def test_runs_merge_per_conversation_and_actor_with_their_grants_joined() -> None:
    actor = RuleActor(5)
    runs = [RuleRun(1, (A,), actor, ((A, ("OPS-1",)),)), RuleRun(1, (B,), actor, ((A, ("OPS-2",)),)), RuleRun(1, (B,))]
    assert _merged(runs) == [RuleRun(1, (B,)), RuleRun(1, (A, B), actor, ((A, ("OPS-1", "OPS-2")),))]


def test_a_run_without_an_actor_keeps_the_short_task_arguments() -> None:
    assert _task_args(RuleRun(3, None)) == [3]
    assert _task_args(RuleRun(3, (A,))) == [3, [str(A)]]
    assert _task_args(RuleRun(3, None, RuleActor(5), ((A, ("OPS-1",)),))) == [
        3,
        None,
        {"user_id": 5, "person_id": None, "api_key_id": None},
        [[str(A), ["OPS-1"]]],
    ]


def test_a_key_past_the_cap_of_the_old_text_is_not_added_when_it_moves_into_the_window() -> None:
    old = " ".join(f"OPS-{n:03d}" for n in range(1, 61))  # 60 keys: the rule reads the first 50
    new = old.replace("OPS-001 ", "")  # OPS-051 now falls inside the window
    assert introduced_keys([(A, old, new)]) == ()
    assert introduced_keys([(A, old, new + " OPS-999")]) == ()  # added, but past the cap of the new text
    assert introduced_keys([(A, old, "OPS-000 " + new)]) == ((A, ("OPS-000",)),)
