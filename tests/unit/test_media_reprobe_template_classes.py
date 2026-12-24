"""The "probe again" controls use only classes the bundled CSS defines, and small buttons only without fields."""

from __future__ import annotations

import pytest

from tests.unit.test_css_classes_defined import _template_class_values, _undefined
from tests.unit.test_knowledge_health_template_classes import THEME

pytestmark = pytest.mark.unit

TEMPLATES = ("pages/admin/_media_reprobe.html", "pages/meetings/_media_reprobe.html")


@pytest.mark.parametrize("name", TEMPLATES)
def test_every_class_is_defined_in_the_bundled_css(name: str) -> None:
    missing = _undefined(_template_class_values((THEME / name).read_text()))
    assert not missing, f"{name} uses classes no bundled stylesheet defines: {missing}"


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_form_posts_with_a_csrf_token_and_no_inline_script(name: str) -> None:
    text = (THEME / name).read_text()
    assert 'method="post"' in text and 'name="csrf_token"' in text
    assert "<script" not in text and " on" + "click=" not in text
