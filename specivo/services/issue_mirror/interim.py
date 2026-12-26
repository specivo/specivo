"""The owner's choices for issue mirroring (first open questions, now answered), each in one place.

Changing one is changing one line:

- ``private`` is not preselected: :data:`PRIVATE_DEFAULT` (the settings
  model's default follows it);
- a private repository feeding a public project forces private issues:
  :func:`forced_private`;
- a default assignee ``$git`` cannot assign when the issue arrives leaves the
  issue unassigned, and the delivery detail says so:
  :data:`UNASSIGNABLE_ASSIGNEE_LEAVES_UNASSIGNED`;
- the default assignee's notification skips the agent-activity filter, like
  the notify list's: :data:`ASSIGNEE_SKIPS_AGENT_FILTER` (the mirror names
  the assignee among the event's direct recipients);
- merge automation skips private issues explicitly:
  :data:`MERGE_AUTOMATION_SKIPS_PRIVATE`.
"""

from __future__ import annotations

#: The "Create as private issues" option starts off.
PRIVATE_DEFAULT = False

#: An unassignable default assignee: create the issue unassigned (True) rather than fail the delivery.
UNASSIGNABLE_ASSIGNEE_LEAVES_UNASSIGNED = True

#: Whether the default assignee's notification of a mirrored issue skips the agent-activity filter.
ASSIGNEE_SKIPS_AGENT_FILTER = True

#: Merge automation never moves a private issue, mirrored or not.
MERGE_AUTOMATION_SKIPS_PRIVATE = True


def forced_private(*, repository_private: bool | None, project_public: bool) -> bool:
    """Whether issues from this repository must be private whatever the setting says.

    A repository a delivery has shown to be private, feeding a public project.
    """
    return bool(repository_private) and project_public
