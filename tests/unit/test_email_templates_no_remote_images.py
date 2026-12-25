"""Notification mail never makes the mail client load an image from another site.

The issue mail shows comments as escaped plain text, never as rendered
Markdown, so an image written in a comment stays text. This guards that: a
template that rendered Markdown, or put a value into an ``<img src>``, would
let a sender's image reach every recipient's mail client.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

EMAIL_TEMPLATES = Path(__file__).resolve().parents[2] / "specivo" / "templates" / "_shared" / "email"


def test_mail_templates_render_no_markdown_and_no_dynamic_images() -> None:
    templates = sorted(EMAIL_TEMPLATES.glob("*.html"))
    assert templates
    for template in templates:
        text = template.read_text()
        assert "markdown" not in text, template.name
        assert re.search(r"<img\b[^>]*\{\{", text) is None, template.name
