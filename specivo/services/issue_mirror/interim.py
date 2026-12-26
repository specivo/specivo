"""The owner's decisions for issue mirroring that are not plain settings.

- "Create as private issues" starts off (the settings model's default).
- A private repository feeding a public project forces private issues
  (:func:`forced_private`).
- A default assignee ``$git`` cannot assign when the issue arrives leaves the
  issue unassigned, and the delivery detail says so.
- The default assignee's notification of a new mirrored issue skips the
  agent-activity filter, like the notify list's.
- Merge automation never moves a private issue, mirrored or not.
"""

from __future__ import annotations


def forced_private(*, repository_private: bool | None, project_public: bool) -> bool:
    """Whether issues from this repository must be private whatever the setting says.

    A repository a delivery has shown to be private, feeding a public project.
    """
    return bool(repository_private) and project_public
