"""Size and media type validation shared by attachment uploads and inbound mail."""

from typing import Literal

# Allowed MIME type allowlist (per Tracker_Attachments Section 5)
ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        # Images
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        # image/svg+xml removed: SVG can contain embedded JavaScript (XSS risk)
        # Documents
        "application/pdf",
        "text/plain",
        "text/markdown",
        "text/csv",
        # Archives
        "application/zip",
        "application/gzip",
        # Code / data
        "text/x-python",
        "text/x-ruby",
        "text/x-yaml",
        "text/yaml",
        "application/json",
        "text/xml",
        # text/html removed: inline HTML rendering enables XSS via uploaded files
        # Office
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        # Catch-all for tests / binary uploads
        "application/octet-stream",
    }
)


def attachment_upload_refusal(
    content_type: str, filesize: int, max_file_size: int
) -> Literal["too_large", "unsupported_type"] | None:
    """Check a file against the same size and type rules used at upload."""
    if filesize > max_file_size:
        return "too_large"
    if content_type not in ALLOWED_CONTENT_TYPES:
        return "unsupported_type"
    return None
