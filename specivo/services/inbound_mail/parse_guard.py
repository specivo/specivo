"""The parse of an inbound message, with a wall-clock deadline that really stops it.

A thread cannot be stopped, and the event loop can stop awaiting one while it
keeps parsing. So the first parse of a message runs in a child process
(``python -I bounded_parser.py``, standard library only, with its own address
space and CPU limits), killed when :data:`PARSE_SECONDS` pass. Only a message
the child parsed in time is parsed again in this process, synchronously, for
the :class:`~specivo.services.inbound_mail.parsing.ParsedMail` handlers need:
the same code on the same bytes, so it finishes as the child did, and the
hard time limit of the Celery task stays the last resort.

Which limit stops which input:

- size: ``MAIL_IN_MAX_MESSAGE_MB`` at intake;
- parts, nesting depth, header length, header count and text, lines: the
  parser itself, as it reads each part (:mod:`.bounded_parser`);
- anything slow those miss: :data:`PARSE_SECONDS` in the child, then the
  child's own CPU and memory limits. The child also reads every part's
  headers as the reply walkers will (``bounded_parser.read_part_headers``),
  since ``policy.default`` parses them lazily, outside the parse itself;
- a stuck process: the task's hard time limit (the row is then reclaimed as a
  stale claim and retried, up to ``MAX_ATTEMPTS``).

A deadline passed or a limit hit raises :class:`UnparseableMailError`, which
the pipeline records as ``rejected / unparseable``.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from specivo.services.inbound_mail import bounded_parser
from specivo.services.inbound_mail.parsing import ParsedMail, UnparseableMailError, parse_mail

logger = logging.getLogger(__name__)

#: Wall-clock seconds the trial parse in the child may take.
PARSE_SECONDS = 20.0
#: How the child is started; ``-I`` keeps the environment and the working directory out of it.
CHILD_COMMAND: tuple[str, ...] = (sys.executable, "-I", str(Path(bounded_parser.__file__)))


async def _trial(raw: bytes, seconds: float) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *CHILD_COMMAND,
        str(int(seconds) + 5),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _err = await asyncio.wait_for(process.communicate(raw), timeout=seconds)
    except BaseException:
        # The deadline, or this task being cancelled: the child never outlives the attempt.
        if process.returncode is None:
            process.kill()
        await asyncio.shield(process.wait())
        raise
    return int(process.returncode or 0), out.decode("ascii", "replace")[:100]


async def parse_with_deadline(raw: bytes, *, seconds: float | None = None) -> ParsedMail:
    """*raw* parsed, or :class:`UnparseableMailError` when it passes a limit or the deadline."""
    deadline = PARSE_SECONDS if seconds is None else seconds
    try:
        code, verdict = await _trial(raw, deadline)
    except TimeoutError as exc:
        raise UnparseableMailError("parse deadline passed") from exc
    if code != 0:
        raise UnparseableMailError(verdict or f"parse failed ({code})")
    return parse_mail(raw)
