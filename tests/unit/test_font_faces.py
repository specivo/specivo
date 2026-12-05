"""The self-hosted fonts and their @font-face rules stay in step.

The UI uses one text family (DM Sans, headings included) and one code family
(JetBrains Mono). Every @font-face source must exist, every shipped font file
must be used, and every family must have its licence text.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

ROOT = Path(__file__).resolve().parents[2]
TOKENS = ROOT / "frontend" / "css" / "tokens.css"
FONTS = ROOT / "specivo" / "static" / "fonts"
LICENSES = ROOT / "specivo" / "static" / "vendor" / "LICENSES"

FAMILIES = {"DM Sans": "dm-sans.OFL.txt", "JetBrains Mono": "jetbrains-mono.OFL.txt"}


def _faces() -> list[tuple[str, str]]:
    css = TOKENS.read_text(encoding="utf-8")
    faces = []
    for body in re.findall(r"@font-face\s*\{(.*?)\}", css, flags=re.S):
        family = re.search(r"font-family:\s*'([^']+)'", body)
        src = re.search(r"url\('\.\./\.\./fonts/([^']+)'\)", body)
        assert family and src, body
        faces.append((family.group(1), src.group(1)))
    return faces


def test_only_the_two_families_are_declared() -> None:
    assert {family for family, _ in _faces()} == set(FAMILIES)


def test_every_face_source_exists_and_every_font_file_is_used() -> None:
    used = {src for _, src in _faces()}
    shipped = {p.name for p in FONTS.glob("*.woff2")}
    assert used <= shipped, f"missing font files: {sorted(used - shipped)}"
    assert shipped <= used, f"font files no @font-face uses: {sorted(shipped - used)}"


def test_display_font_is_the_body_family() -> None:
    css = TOKENS.read_text(encoding="utf-8")
    assert re.search(r"--sp-font-display:\s*var\(--sp-font-body\)\s*;", css)


@pytest.mark.parametrize(("family", "licence"), sorted(FAMILIES.items()))
def test_every_family_has_its_licence(family: str, licence: str) -> None:
    assert (LICENSES / licence).is_file(), family
    assert f"## {family} " in (ROOT / "THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
