"""The tinted small buttons (danger, success, warning) outrank the neutral small-button rule.

The neutral rule is ``.sp-btn-sm:not(…):not(…):not(…):not(…)``: each ``:not(.x)`` counts as a class,
so a plain ``.sp-btn-sm.danger`` lost to it on every property and rendered grey.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BUTTONS = Path(__file__).resolve().parents[2] / "frontend/css/buttons.css"
_RULE = re.compile(r"([^{}]+)\{([^}]*)\}")
# Classes and pseudo-classes; a :not() adds its argument's class, not itself.
_CLASS_LIKE = re.compile(r"\.[\w-]+|:(?!not\()[\w-]+")


def _rules() -> dict[str, str]:
    text = re.sub(r"/\*.*?\*/", "", BUTTONS.read_text(), flags=re.DOTALL)
    return {selector.strip(): body for selector, body in _RULE.findall(text)}


def _specificity(selector: str) -> int:
    return len(_CLASS_LIKE.findall(selector))


def _neutral(hover: bool) -> str:
    return next(s for s in _rules() if s.startswith(".sp-btn-sm:not(") and s.endswith(":hover") == hover)


@pytest.mark.parametrize("kind", ["danger", "success", "warning"])
@pytest.mark.parametrize("hover", [False, True], ids=["rest", "hover"])
def test_a_tinted_small_button_outranks_the_neutral_rule(kind: str, hover: bool) -> None:
    tinted = [s for s in _rules() if s.startswith(f".sp-btn-sm.{kind}") and s.endswith(":hover") == hover]
    assert tinted, f"no .sp-btn-sm.{kind} rule"
    for selector in tinted:
        assert _specificity(selector) > _specificity(_neutral(hover)), selector
