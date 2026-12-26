"""What processing a repository delivery did, and the delivery log's text limit.

Shared by the delivery intake, processing, retry and the handlers of each
event kind, so none of them imports another only for these.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: ``repository_deliveries.detail`` keeps at most this many characters.
DETAIL_MAX_LENGTH = 1000


def cut_detail(value: str | None, limit: int = DETAIL_MAX_LENGTH) -> str | None:
    """*value* cut to *limit* characters (the delivery log's limit by default), without NUL; None stays None.

    A detail can quote the payload (a repository name), and PostgreSQL text refuses NUL.
    """
    return None if value is None else value.replace("\x00", "")[:limit]


@dataclass
class ProcessResult:
    """What processing a delivery did; ``detail`` goes to the delivery log."""

    status: str
    detail: str
    new_links: list[tuple[int, int]] = field(default_factory=list)
    #: A fixed code for the delivery log (``repository_deliveries.reason``).
    reason: str | None = None
    #: Drop the stored payload with this outcome (a finished ``issues`` delivery).
    clear_payload: bool = False
    #: A mirrored issue's ``(integration id, description)``: its images are copied after commit.
    mirrored_images: tuple[int, str] | None = None
