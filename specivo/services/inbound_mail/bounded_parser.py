"""A MIME parser that enforces its limits where the work is done, for every part, while it runs.

:func:`parse_bounded` is :mod:`email`'s own feed parser with three hooks:

- the parser's ``_new_message`` (called once per MIME part, nested
  ``message/rfc822`` included) counts parts against :data:`PARTS_MAX` and
  checks the nesting depth against :data:`PARTS_DEPTH_MAX`;
- the policy's ``header_source_parse`` (called once per header line of every
  part) refuses a header longer than :data:`HEADER_VALUE_MAX`, more than
  :data:`HEADERS_MAX` headers and more than :data:`HEADER_BYTES_MAX` of header
  text in all;
- the input is fed in chunks and its lines are counted with the parser's own
  line-end rule (``\\r\\n``, ``\\r`` or ``\\n``) against :data:`LINES_MAX`.

Each raises :class:`MailLimitError` the moment its limit is passed, so neither
memory nor time grows past the limits. The total size is capped before this
by ``MAIL_IN_MAX_MESSAGE_MB``. Whatever is left (a pathological case the
counts do not cover) is ended by the hard time limit of the Celery task the
parse runs in.

``_new_message`` and ``_msgstack`` are private to :mod:`email.feedparser`;
the unit tests pin them, so a Python upgrade that changes them fails loudly.
"""

from __future__ import annotations

import re
from email.feedparser import BytesFeedParser
from email.message import EmailMessage
from email.policy import EmailPolicy
from typing import Any

#: MIME parts one message may have (the message itself counts as one).
PARTS_MAX = 100
#: How deep parts may nest (the message itself is depth 1).
PARTS_DEPTH_MAX = 10
#: The longest header (name, value and folded lines), in characters.
HEADER_VALUE_MAX = 16 * 1024
#: Headers in all parts together.
HEADERS_MAX = 2000
#: Header text in all parts together, in characters (the top-level block alone is held to the same).
HEADER_BYTES_MAX = 256 * 1024
#: Lines a message may have.
LINES_MAX = 1_000_000

_CHUNK = 64 * 1024
# The line ends the feed parser splits on (email.feedparser.NLCRE_crack), as bytes.
_LINE_END = re.compile(rb"\r\n|\r|\n")


class MailLimitError(ValueError):
    """The message passes one of the parser's limits; the text names which."""


class _Budget:
    __slots__ = ("header_chars", "headers")

    def __init__(self) -> None:
        self.headers = 0
        self.header_chars = 0


class _BoundedPolicy(EmailPolicy):
    """``policy.default`` that counts every header the parser reads, in every part."""

    budget: _Budget | None = None

    def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
        size = sum(len(line) for line in sourcelines)
        budget = self.budget
        if budget is not None:
            budget.headers += 1
            budget.header_chars += size
            if budget.headers > HEADERS_MAX:
                raise MailLimitError("too many headers")
            if budget.header_chars > HEADER_BYTES_MAX:
                raise MailLimitError("header text too large")
        if size > HEADER_VALUE_MAX:
            raise MailLimitError("header too long")
        result: tuple[str, str] = super().header_source_parse(sourcelines)
        return result


class _BoundedFeedParser(BytesFeedParser):
    """The feed parser, counting parts and nesting depth as it creates each part."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.parts = 0

    def _new_message(self) -> None:
        self.parts += 1
        if self.parts > PARTS_MAX:
            raise MailLimitError("too many parts")
        if len(self._msgstack) >= PARTS_DEPTH_MAX:  # type: ignore[attr-defined]
            raise MailLimitError("nested too deep")
        super()._new_message()  # type: ignore[misc]


def parse_bounded(raw: bytes) -> EmailMessage:
    """*raw* parsed with ``policy.default``; raises :class:`MailLimitError` past a limit."""
    policy = _BoundedPolicy(budget=_Budget())  # type: ignore[call-overload]  # the stubs know only the stock fields
    parser = _BoundedFeedParser(policy=policy)
    lines = 0
    for start in range(0, len(raw), _CHUNK):
        chunk = raw[start : start + _CHUNK]
        # A "\r\n" split across two chunks counts twice: a conservative over-count.
        lines += sum(1 for _ in _LINE_END.finditer(chunk))
        if lines > LINES_MAX:
            raise MailLimitError("too many lines")
        parser.feed(chunk)
    message = parser.close()
    if not isinstance(message, EmailMessage):  # pragma: no cover - the policy's factory is EmailMessage
        raise MailLimitError("not a message")
    return message


# ---------------------------------------------------------------------------
# The child process of parse_guard: a trial parse that can be killed
# ---------------------------------------------------------------------------

#: Address space the trial parse may use, in bytes (where the platform enforces it).
CHILD_MEMORY_MAX = 1024 * 1024 * 1024


def read_part_headers(message: EmailMessage) -> None:
    """Read every part's headers the way the reply walkers will, so their cost counts against the deadline.

    ``policy.default`` parses a header again on every read, and the parse
    itself never reads ``Content-Disposition``, ``Content-Transfer-Encoding``
    or ``Content-ID``. The walkers in :mod:`.mime_parts`, :mod:`.attachments`
    and :mod:`.reply_text` do, in the worker. Reading them here first means a
    message whose headers are slow to read misses the child's deadline and is
    unparseable, instead of costing the worker that time on every attempt.

    A ``Content-Disposition`` that cannot be read is the walkers' business
    (``mime_parts.disposition`` and ``filename`` catch the same errors); any
    other header that raises would crash the walkers too, so it makes the
    message unparseable here.
    """
    for part in message.walk():
        part.get_content_type()
        part.get_content_charset()
        part.get_param("start")
        part.get("Content-ID")
        part.get("Content-Transfer-Encoding")
        for read in (part.get_content_disposition, part.get_filename):
            try:
                read()
            except LookupError, ValueError, RecursionError:
                continue


def _limit_child(cpu_seconds: int) -> None:
    try:
        import resource
    except ImportError:  # pragma: no cover - not POSIX
        return
    for limit, value in ((resource.RLIMIT_AS, CHILD_MEMORY_MAX), (resource.RLIMIT_CPU, cpu_seconds)):
        try:
            resource.setrlimit(limit, (value, value))
        except ValueError, OSError:  # pragma: no cover - the platform does not enforce this one
            continue


def _child_main(argv: list[str]) -> int:
    """Parse the message on stdin; exit 0 when it parses, 2 (the limit on stdout) when it passes one."""
    import sys

    _limit_child(int(argv[1]) if len(argv) > 1 else 60)
    raw = sys.stdin.buffer.read()
    try:
        read_part_headers(parse_bounded(raw))
    except MailLimitError as exc:
        sys.stdout.write(str(exc))
        return 2
    except Exception as exc:  # noqa: BLE001 - any failure is the verdict, named by its class only
        sys.stdout.write(type(exc).__name__)
        return 3
    return 0


if __name__ == "__main__":  # pragma: no cover - run as a script by parse_guard, in its own process
    import sys

    sys.exit(_child_main(sys.argv))
