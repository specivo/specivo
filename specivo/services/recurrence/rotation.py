"""Assignee rotation strategies for recurring patterns.

Pure functions with no side effects: given a rotation configuration and the
current rotation index, they decide who the next occurrence is assigned to and
return the advanced index. The service layer persists the new index back onto
the pattern.

Only ``round_robin`` is implemented today. Unknown strategies fall back to
round-robin rather than raising, so a misconfigured (or future) strategy never
breaks generation.

Roster contract (enforced by the service layer, NOT here)
---------------------------------------------------------
This module is deliberately DB-free, so it cannot inspect project membership or
roles. It treats ``user_ids`` as an already-vetted, already-ordered roster and
simply cycles through it. The service layer that builds ``assignee_rotation``
MUST, before persisting:

- include only users who are members of the pattern's own project (drop
  non-members / departed users), and
- order the roster managers/admins first by default.

If that list is empty after filtering, rotation is treated as disabled here
(``user_ids`` empty -> ``(None, index)``).

People on a vetted roster can still stop being assignable later (deactivated,
removed from the project, no longer listable for the author's person). The
generator asks which roster entries are assignable at generation time and
passes them to :func:`next_assignable`, which picks the next of them.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass


def rotation_user_ids(rotation_cfg: dict | None) -> list[int]:
    """The roster of a rotation config, in order; empty when rotation is disabled."""
    if not rotation_cfg:
        return []
    return list(rotation_cfg.get("user_ids") or [])


@dataclass(frozen=True)
class RotationPick:
    """The outcome of :func:`next_assignable`."""

    #: Who the occurrence goes to, or None when no roster entry is assignable (or rotation is off).
    user_id: int | None
    #: The rotation index to store on the pattern.
    next_index: int
    #: The roster entries whose turn it was but who could not be assigned, in turn order.
    passed_over: tuple[int, ...]


def next_assignable(rotation_cfg: dict | None, index: int, assignable: Collection[int]) -> RotationPick:
    """Pick the next roster entry, from the cursor *index* on, that is in *assignable*.

    Turn order when someone cannot be assigned: **the skipped member loses
    that turn.** The cursor moves to just past the member who got the
    occurrence, exactly as if the skipped entries had taken their turns, so
    the roster stays one plain cycle. With ``[A, B, C]`` and B inactive the
    occurrences go A, C, A, C, ...; once B is assignable again the cycle
    picks B up in B's own place, without B being owed the turns it missed
    and without anyone getting two occurrences in a row because of it.

    When no roster entry is assignable the occurrence goes unassigned and the
    cursor stays where it is: nobody took a turn, so the member whose turn it
    was is first again at the next occurrence.
    """
    user_ids = rotation_user_ids(rotation_cfg)
    in_turn = [user_ids[(index + step) % len(user_ids)] for step in range(len(user_ids))]
    for step, candidate in enumerate(in_turn):
        if candidate in assignable:
            return RotationPick(user_id=candidate, next_index=index + step + 1, passed_over=tuple(in_turn[:step]))
    return RotationPick(user_id=None, next_index=index, passed_over=tuple(in_turn))


def next_assignee(rotation_cfg: dict | None, index: int) -> tuple[int | None, int]:
    """Pick the next assignee from a rotation config.

    Args:
        rotation_cfg: e.g. ``{"user_ids": [3, 7, 9], "strategy": "round_robin"}``.
            ``None``, empty, or missing/empty ``user_ids`` disables rotation.
        index: the current rotation index (monotonically increasing counter).

    Returns:
        A ``(user_id, next_index)`` tuple. When rotation is disabled the result
        is ``(None, index)`` — the caller keeps whatever assignee the template
        already specifies and the index is left untouched. Otherwise the chosen
        user is ``user_ids[index % len(user_ids)]`` and the index is advanced
        by one (the counter grows without bound; only its modulo matters).
    """
    if not rotation_cfg:
        return None, index

    user_ids = rotation_cfg.get("user_ids")
    if not user_ids:
        return None, index

    # Only round_robin exists for now; unknown strategies default to it instead
    # of raising, so generation never breaks on a misconfigured strategy.
    chosen = user_ids[index % len(user_ids)]
    return chosen, index + 1
