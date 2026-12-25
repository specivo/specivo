"""Traversal of the bounded MIME tree delivered by the inbound parser."""

from collections.abc import Iterator
from email.message import Message


def _related_body(part: Message, children: list[Message]) -> list[Message]:
    start = part.get_param("start")
    if start:
        for child in children:
            if child["Content-ID"] == start:
                return [child]
    return children[:1]


def iter_parts(mail: Message, *, body_only: bool = False) -> Iterator[Message]:
    """Visit parts in message order without entering an attached email or multipart file."""
    pending = [mail]
    while pending:
        part = pending.pop()
        if (
            part.get_content_maintype() == "multipart"
            and part.get_content_disposition() != "attachment"
            and not part.get_filename()
            and isinstance(payload := part.get_payload(), list)
        ):
            children = [child for child in payload if isinstance(child, Message)]
            if body_only and part.get_content_subtype() == "related":
                pending.extend(_related_body(part, children))
            else:
                pending.extend(reversed(children))
        else:
            yield part
