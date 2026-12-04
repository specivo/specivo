"""Meeting reads name users in one place, so the "who may be named" rule holds on every path.

``meeting_participants.people_out`` names a user only when the reader, and
the person an agent acts for, may both list them. Any other module that
built a ``ParticipantUserOut`` itself could name a user past that rule.
"""

from __future__ import annotations

import re
from pathlib import Path

import specivo

ROOT = Path(specivo.__file__).parent
ALLOWED = {ROOT / "services" / "meeting_participants.py"}


def test_participant_user_out_is_built_only_by_people_out() -> None:
    built = re.compile(r"(?<!class )\bParticipantUserOut\(")
    offenders = sorted(
        str(path.relative_to(ROOT))
        for path in ROOT.rglob("*.py")
        if path not in ALLOWED and built.search(path.read_text(encoding="utf-8"))
    )
    assert offenders == []
