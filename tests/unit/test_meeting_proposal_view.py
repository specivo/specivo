"""The proposals review's formatting: who proposed and decided, in words, and the "Edit and accept" form's edits."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.schemas.meeting_proposal import ProposalAgentOut, ProposalProvenanceOut
from specivo.web.meeting_proposal_view import (
    KEEP_ASSIGNEE,
    ProposalFormError,
    accept_options,
    proposal_label,
    proposer_label,
)


def _prov(**fields: Any) -> ProposalProvenanceOut:
    base: dict[str, Any] = {"origin": "agent", "acting": "on_behalf_of", "confirmation": "unconfirmed"}
    return ProposalProvenanceOut(**{**base, **fields})


@pytest.mark.parametrize(
    ("fields", "label"),
    [
        (
            {"agent": ProposalAgentOut(client="claude-code"), "by": "build-bot", "on_behalf_of": "alex"},
            "Proposed by claude-code on behalf of alex",
        ),
        ({"by": "build-bot", "on_behalf_of": "a person"}, "Proposed by build-bot on behalf of a person"),
        ({"by": "a person", "acting": "autonomous"}, "Proposed by an agent, acting on its own"),
        ({"by": "build-bot", "acting": "unknown", "on_behalf_of": "unknown"}, "Proposed by build-bot"),
        ({"origin": "llm", "on_behalf_of": "priya"}, "Proposed by the project's model (started by priya)"),
        ({"origin": "llm", "acting": "autonomous"}, "Proposed by the project's model (automatic)"),
        ({"origin": "llm", "acting": "unknown", "on_behalf_of": "unknown"}, "Proposed by the project's model"),
    ],
)
def test_proposer_label(fields: dict[str, Any], label: str) -> None:
    assert proposer_label(_prov(**fields)) == label


@pytest.mark.parametrize(
    ("fields", "suffix"),
    [
        ({"confirmation": "confirmed", "decided_by": "priya"}, ", accepted by priya"),
        ({"confirmation": "confirmed_channel_unknown", "decided_by": "priya"}, ", accepted by priya"),
        (
            {"confirmation": "agent_confirmed", "decided_by": "review-bot", "decided_on_behalf_of": "priya"},
            ", accepted by review-bot on behalf of priya",
        ),
        ({"confirmation": "rejected", "decided_by": "a person"}, ", rejected by a person"),
        ({"confirmation": "unconfirmed"}, ""),
    ],
)
def test_proposal_label_adds_who_decided(fields: dict[str, Any], suffix: str) -> None:
    prov = _prov(by="build-bot", on_behalf_of="alex", **fields)
    assert proposal_label(prov) == "Proposed by build-bot on behalf of alex" + suffix


def test_only_changed_fields_become_edits_and_an_emptied_optional_one_clears() -> None:
    payload = {"title": "Hosted export first", "statement": "Ship it.", "rationale": "Asked for"}
    typed = {"title": "Hosted export first", "statement": "Ship it soon.", "rationale": ""}
    options = accept_options("decision", typed, payload, create_issue=False, tracker_id="")
    assert options.edits == {"statement": "Ship it soon.", "rationale": None}
    assert options.issue_tracker_id is None


def test_nothing_changed_sends_no_edits() -> None:
    payload = {"text": "Send the sample", "assignee": "alex"}
    typed = {"text": "Send the sample", "assignee": KEEP_ASSIGNEE, "due_date": ""}
    assert accept_options("action_item", typed, payload, create_issue=False, tracker_id="").edits is None


def test_an_empty_required_field_is_refused_with_its_name() -> None:
    with pytest.raises(ProposalFormError) as caught:
        accept_options("decision", {"title": "", "statement": "x"}, {}, create_issue=False, tracker_id="")
    assert caught.value.field == "title"


def test_an_issue_needs_a_tracker_and_only_an_action_item_gets_one() -> None:
    typed = {"text": "Send the sample"}
    with pytest.raises(ProposalFormError) as caught:
        accept_options("action_item", typed, {"text": "Send the sample"}, create_issue=True, tracker_id="x")
    assert caught.value.field == "tracker_id"
    options = accept_options("action_item", typed, {"text": "Send the sample"}, create_issue=True, tracker_id="3")
    assert options.issue_tracker_id == 3
    link = accept_options("link", {"target": "ACME-1", "link_type": "discussed"}, {"target": "ACME-1"},
                          create_issue=True, tracker_id="3")  # fmt: skip
    assert link.issue_tracker_id is None
    assert link.edits == {"link_type": "discussed"}


def test_a_link_type_outside_the_list_is_refused() -> None:
    with pytest.raises(ProposalFormError):
        accept_options("link", {"target": "ACME-1", "link_type": "owns"}, {}, create_issue=False, tracker_id="")
