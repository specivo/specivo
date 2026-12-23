"""The capabilities snapshot keeps only the contract's known fields, each bounded; the rest is refused or dropped."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from specivo.services.speech.capabilities import CapabilitiesError, parse_capabilities
from tests.fixtures.speech_service import CAPABILITIES


def _answer(**changes: Any) -> dict[str, Any]:
    answer = copy.deepcopy(CAPABILITIES)
    answer.update(changes)
    return answer


def test_a_contract_answer_is_kept_as_it_is() -> None:
    assert parse_capabilities(copy.deepcopy(CAPABILITIES)) == CAPABILITIES


def test_unknown_and_free_form_fields_are_dropped() -> None:
    answer = _answer(operator_notes={"x": "y"}, processing_policy="unknown yet")
    answer["models"][0].update(capabilities={"anything": 1}, devices=[{"kind": "cpu"}], licence={"spdx": "MIT"})
    answer["features"]["future_flag"] = True
    assert parse_capabilities(answer) == CAPABILITIES


def test_an_older_service_without_the_conversion_lists_is_accepted() -> None:
    answer = _answer()
    del answer["conversion_presets"], answer["conversion_formats"]
    kept = parse_capabilities(answer)
    assert kept["conversion_presets"] == [] and kept["conversion_formats"] == []


@pytest.mark.parametrize(
    "answer",
    [
        [],
        "capabilities",
        {k: v for k, v in CAPABILITIES.items() if k != "features"},
        _answer(limits={"max_upload_bytes": -1}),
        _answer(tiers=["t"] * 101),
        _answer(languages=[{"code": "x" * 36}]),
        _answer(models=[{"id": ""}]),
        _answer(pools=[{"name": "p", "workers": "many"}]),
        _answer(models=[{"id": "m"}] * 501),
    ],
)
def test_answers_outside_the_contract_are_refused(answer: Any) -> None:
    with pytest.raises(CapabilitiesError):
        parse_capabilities(answer)


def test_the_error_names_fields_but_not_their_values() -> None:
    with pytest.raises(CapabilitiesError) as caught:
        parse_capabilities(_answer(tiers=["secret-looking-value" * 20]))
    assert "tiers" in str(caught.value)
    assert "secret-looking-value" not in str(caught.value)
