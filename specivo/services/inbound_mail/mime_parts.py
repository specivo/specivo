"""Traversal of the bounded MIME tree delivered by the inbound parser.

Read a part's ``Content-Disposition`` only through :func:`disposition` and
:func:`filename`, never ``part.get_content_disposition()`` or
``part.get_filename()``. The lazy ``policy.default`` header object decodes an
RFC 2231 ``filename*`` with the charset the sender names and catches only
``LookupError``. A charset whose decoder fails on the bytes (``utf-16''%00``),
one that is not a text codec (``idna``) or a NUL in its name raises
``UnicodeError`` or ``ValueError`` on every read of the header, and comments
nested a thousand deep raise ``RecursionError``. ``parse_mail`` cannot see
this, because the parser never reads that header itself. (``Content-Type``
is read while parsing, so one that raises already makes the mail
unparseable; one that is merely slow is paid on every read, which the parse
child measures: ``bounded_parser.read_part_headers``.)
"""

import re
from collections.abc import Iterator
from email.message import Message
from email.utils import collapse_rfc2231_value

#: What :func:`filename` gives for a ``Content-Disposition`` it cannot read: a name, so the part stays a file.
UNREADABLE_FILENAME = "attachment"
# A ``filename`` parameter in any RFC 2231 form: plain, ``filename*`` or a ``filename*N`` / ``filename*N*`` section.
_FILENAME_PARAM = re.compile(r";\s*filename(?:\*\d+)?\*?\s*=", re.IGNORECASE)


def _raw_disposition(part: Message) -> str | None:
    """The first ``Content-Disposition`` value as the sender wrote it, never parsed into a header object."""
    return next((str(value) for key, value in part.raw_items() if key.lower() == "content-disposition"), None)


def disposition(part: Message) -> str | None:
    """``part.get_content_disposition()``, or the bare token of a header whose parameters cannot be decoded."""
    try:
        return part.get_content_disposition()
    # The stdlib already catches LookupError for the charset; ValueError covers UnicodeError.
    except LookupError, ValueError, RecursionError:
        raw = _raw_disposition(part) or ""
        return raw.partition(";")[0].strip().lower() or None


def filename(part: Message) -> str | None:
    """``part.get_filename()``, for a ``Content-Disposition`` that cannot be decoded too.

    When that header has a ``filename`` parameter, the part gets
    :data:`UNREADABLE_FILENAME`, so it stays a file and never becomes the reply
    body. When the bad parameter is another one, the part has the name its
    ``Content-Type`` gives, as ``get_filename`` would (that header is already
    read at parse time), so a body with an odd parameter stays a body.
    """
    try:
        return part.get_filename()
    # The stdlib already catches LookupError for the charset; ValueError covers UnicodeError.
    except LookupError, ValueError, RecursionError:
        if _FILENAME_PARAM.search(_raw_disposition(part) or ""):
            return UNREADABLE_FILENAME
        name = part.get_param("name")
        return None if name is None else collapse_rfc2231_value(name).strip()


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
            and disposition(part) != "attachment"
            and not filename(part)
            and isinstance(payload := part.get_payload(), list)
        ):
            children = [child for child in payload if isinstance(child, Message)]
            if body_only and part.get_content_subtype() == "related":
                pending.extend(_related_body(part, children))
            else:
                pending.extend(reversed(children))
        else:
            yield part
