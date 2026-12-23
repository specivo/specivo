"""The meetings part of the agent setup guide (``specivo.mcp.docs``)."""

from __future__ import annotations

MEETINGS_WORKFLOW = """### Meetings (toolset `meetings`)
Cite passages as `meeting:ACME/12#p34`; the numbers never change. You see only meetings you may open.
1. `specivo_list_meetings(project_key)`, then `specivo_show_meeting(ref, include=[...])`.
2. `specivo_read_transcript(ref, limit=100, budget_tokens=4000)`; call again with `from_number=<next_from>`.
3. Import your own transcript: `specivo_import_transcript(ref, content)` (dry run by default),
   then `dry_run=false`; map unknown labels with `specivo_meeting_speakers(op="map")`.
4. Fix with `specivo_edit_passage`, link with
   `specivo_link_passage(ref, op="link", number=34, other_ref="ACME-41")` (also `create_issue`,
   `decision`, `action_item`).
5. No model in Specivo: propose outcomes with `specivo_meeting_proposals(ref, op="propose", items=[...])`;
   a person accepts or rejects each."""
