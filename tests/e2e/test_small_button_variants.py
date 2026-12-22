"""The tinted small buttons render in their colour in the browser, not the neutral grey.

The neutral small-button rule once outranked ``.sp-btn-sm.danger``, so Remove and Delete buttons in
table rows came out grey. This draws each variant on a real page and reads the computed colours.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page

pytestmark = [pytest.mark.e2e]

_READ = """
([cls, token]) => {
  const button = document.createElement('button');
  button.className = cls;
  button.textContent = 'Sample';
  document.querySelector('main, body').appendChild(button);
  const probe = document.createElement('span');
  probe.style.color = `var(${token})`;
  document.body.appendChild(probe);
  const out = { color: getComputedStyle(button).color, expected: getComputedStyle(probe).color };
  button.remove();
  probe.remove();
  return out;
}
"""


@pytest.mark.parametrize(
    ("cls", "token"),
    [
        ("sp-btn sp-btn-sm danger", "--sp-danger-text"),
        ("sp-btn-sm danger", "--sp-danger-text"),
        ("sp-btn sp-btn-sm success", "--sp-success-text"),
        ("sp-btn-sm warning", "--sp-warning-text"),
        ("sp-btn sp-btn-sm", "--sp-text-secondary"),
    ],
)
def test_a_small_button_variant_has_its_own_text_colour(auth_page: Page, cls: str, token: str) -> None:
    auth_page.goto("/")
    result = auth_page.evaluate(_READ, [cls, token])
    assert result["color"] == result["expected"], result
