"""Structured JSON logging configuration.

In production (debug=False) each log line is a JSON object with the fields:
  timestamp, level, logger, message, request_id

In debug mode a human-readable format is used instead for easier local dev.

File logging: when LOG_FILE is set (or the default /app/data/logs/app/specivo.log
exists), logs are also written to a rotating file. Sensitive values (passwords,
tokens, secrets, emails, usernames) are masked automatically.
"""

import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

# Patterns that should be masked in file logs.
_SENSITIVE_PATTERNS = re.compile(
    r"("
    # key=value patterns for sensitive keys
    r"(?:password|passwd|secret|token|authorization|cookie|api[_-]?key|credential|dsn)"
    r"\s*[:=]\s*"
    r")"
    r"(\S+)",
    re.IGNORECASE,
)

# Specivo Speech API keys (``ssk_...``) and webhook signing secrets (``whsec_...``), wherever they appear.
_SPEECH_SECRET_PATTERN = re.compile(r"(?<![A-Za-z0-9])(ssk_|whsec_)[A-Za-z0-9+/=_-]+")

# Email addresses: user part → masked
_EMAIL_PATTERN = re.compile(r"([a-zA-Z0-9_.+-]+)@([a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)")

# login="username" or user="username" patterns (but not user_id, user %d, etc.)
_USERNAME_PATTERN = re.compile(
    r"(?:login|username|user_name|display_name)"
    r'(\s*[:=]\s*["\']?)'
    r"([^\"',\s}]+)",
    re.IGNORECASE,
)


# Keep only the first eight characters of tokens carried in request paths.
# The token prefix is possessive so the lookahead makes redaction idempotent
# when the record passes through both the logger and its handlers.
FEED_PATH_MARKER = "/calendar/feeds/"
MAIL_SOURCE_PATH_MARKER = "/mail/inbound/"
_TOKEN_PATH_MARKERS = (FEED_PATH_MARKER, MAIL_SOURCE_PATH_MARKER, "/hermes/events/")
_TOKEN_PATH_PATTERN = re.compile(
    "(" + "|".join(map(re.escape, _TOKEN_PATH_MARKERS)) + r")([A-Za-z0-9_-]{1,8}+)(?!\.\.\.)[A-Za-z0-9_%-]*"
)

#: The chat's id at its platform in a source's URLs can be a phone number.
_CHAT_PATH_MARKER = "/conversation-sources/"
_CHAT_PATH_PATTERN = re.compile(r"(/conversation-sources/\d+/chats/)(?!\.\.\.)[^/?\s\"']+")


def redact_feed_tokens(text: str) -> str:
    """Cut calendar feed, HTTP mail source and Hermes receiver tokens to their prefixes, and drop chat ids."""
    return _CHAT_PATH_PATTERN.sub(r"\1...", _TOKEN_PATH_PATTERN.sub(r"\1\2...", text))


# PostgreSQL's DETAIL of a check or partition violation repeats the whole row ("Failing row contains (...)"),
# which can hold a transcript's text: only the fact may reach a log. The row can contain anything (a line that
# looks like "HINT:" or an exception name), so everything from the marker on is cut, up to the last
# "\n[SQL:" SQLAlchemy appends (written after the driver's message), or to the end.
_FAILING_ROW_MARKER = "Failing row contains"
_SQL_TAIL = "\n[SQL:"


def redact_failing_rows(text: str) -> str:
    """*text* with everything from "Failing row contains" to the last ``\n[SQL:`` (or the end) cut out."""
    start = text.find(_FAILING_ROW_MARKER)
    if start < 0:
        return text
    cut = start + len(_FAILING_ROW_MARKER)
    tail = text.rfind(_SQL_TAIL, cut)
    return text[:cut] + " (redacted)" + (text[tail:] if tail >= 0 else "")


def _redact(text: str) -> str:
    return redact_failing_rows(redact_feed_tokens(text))


def _needs_redaction(text: str) -> bool:
    return _FAILING_ROW_MARKER in text or any(marker in text for marker in (*_TOKEN_PATH_MARKERS, _CHAT_PATH_MARKER))


class FeedTokenFilter(logging.Filter):
    """Redact URL path tokens and database row details in a record's message (and its arguments).

    A row detail is the "Failing row contains (...)" PostgreSQL adds to a
    check or partition violation: it can carry a passage's text.

    Installed on the root handlers and on uvicorn's own loggers by
    :func:`install_feed_token_redaction`, so an access log line, a debug SQL
    line or an error naming the URL never carries the token.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a broken record is the formatter's problem, not ours
            return True
        if _needs_redaction(message):
            record.msg = _redact(message)
            record.args = None
        _redact_traceback(record)
        if record.stack_info and _needs_redaction(record.stack_info):
            record.stack_info = _redact(record.stack_info)
        return True


def _redact_traceback(record: logging.LogRecord) -> None:
    """Format the record's traceback now and keep it redacted in ``exc_text``.

    A filter runs before any formatter, when ``exc_text`` is still empty, so
    the traceback is formatted here. When it names a URL carrying a token, ``exc_info``
    is dropped: every formatter then writes the redacted ``exc_text`` instead
    of formatting the exception again.
    """
    if record.exc_info and not record.exc_text:
        record.exc_text = logging.Formatter().formatException(record.exc_info)
    if record.exc_text and _needs_redaction(record.exc_text):
        record.exc_text = _redact(record.exc_text)
        record.exc_info = None


_FEED_TOKEN_FILTER = FeedTokenFilter()

#: The loggers that write a request's path on their own handlers.
_PATH_LOGGERS = ("uvicorn.access", "uvicorn.error", "gunicorn.access", "gunicorn.error")


def install_feed_token_redaction() -> None:
    """Put :class:`FeedTokenFilter` on the root handlers and the server's loggers (idempotent)."""
    for handler in logging.getLogger().handlers:
        if _FEED_TOKEN_FILTER not in handler.filters:
            handler.addFilter(_FEED_TOKEN_FILTER)
    for name in _PATH_LOGGERS:
        target = logging.getLogger(name)
        if _FEED_TOKEN_FILTER not in target.filters:
            target.addFilter(_FEED_TOKEN_FILTER)
        for handler in target.handlers:
            if _FEED_TOKEN_FILTER not in handler.filters:
                handler.addFilter(_FEED_TOKEN_FILTER)


def _mask(value: str) -> str:
    """Mask a sensitive value, keeping first and last char if long enough."""
    if len(value) <= 4:
        return "***"
    return value[0] + "***" + value[-1]


def _sanitize(message: str) -> str:
    """Remove sensitive data from a log message."""
    # Mask key=value secrets
    message = _SENSITIVE_PATTERNS.sub(lambda m: m.group(1) + "***", message)
    message = _SPEECH_SECRET_PATTERN.sub(lambda m: m.group(1) + "***", message)
    # Mask email user parts
    message = _EMAIL_PATTERN.sub(lambda m: _mask(m.group(1)) + "@" + m.group(2), message)
    # Mask usernames in login=/username= patterns
    message = _USERNAME_PATTERN.sub(lambda m: m.group(0).replace(m.group(2), _mask(m.group(2))), message)
    return message  # noqa: RET504


class _SanitizingFilter(logging.Filter):
    """Strip sensitive data from log records before they reach file handlers."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _sanitize(str(record.msg))
        if record.exc_text:
            record.exc_text = _sanitize(record.exc_text)
        return True


class _JSONFormatter(logging.Formatter):
    """Emit each log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None),
        }

        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exc_info"] = record.exc_text

        return json.dumps(payload, ensure_ascii=False)


class _SanitizedJSONFormatter(_JSONFormatter):
    """JSON formatter that sanitizes sensitive data before writing."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": _sanitize(record.getMessage()),
            "request_id": getattr(record, "request_id", None),
        }

        if record.exc_info:
            payload["exc_info"] = _sanitize(self.formatException(record.exc_info))
        elif record.exc_text:
            payload["exc_info"] = _sanitize(record.exc_text)

        return json.dumps(payload, ensure_ascii=False)


# Default log file path (inside the Docker data volume). In logs/app/, which the
# app user owns: rotating renames files, and logs/ itself is not the app's.
_DEFAULT_LOG_FILE = "/app/data/logs/app/specivo.log"
_LOG_MAX_BYTES = 1024 * 1024 * 1024  # 1 GB per file
_LOG_BACKUP_COUNT = 5  # keep 5 rotated files (5 GB total)


#: HTTP client libraries that log each request URL at INFO or DEBUG; URLs can carry tokens.
_HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")


def quiet_http_client_logs() -> None:
    """Keep httpx and httpcore at WARNING, so no request URL (with a token in its query) is logged."""
    for name in _HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def setup_logging(debug: bool = False) -> None:
    """Configure root logger.

    Args:
        debug: When *True* use a human-readable format; when *False* emit
               structured JSON suitable for log aggregation pipelines.
    """
    level = logging.DEBUG if debug else logging.INFO

    handler = logging.StreamHandler(sys.stdout)

    if debug:
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s %(levelname)-8s %(name)s  %(message)s",
                datefmt="%H:%M:%S",
            )
        )
    else:
        handler.setFormatter(_JSONFormatter())

    root = logging.getLogger()
    root.setLevel(level)
    # Remove any handlers added by basicConfig or uvicorn before we run.
    root.handlers.clear()
    root.addHandler(handler)

    # File handler — persistent, sanitized, rotated.
    log_file = os.environ.get("LOG_FILE", _DEFAULT_LOG_FILE)
    if log_file:
        log_dir = os.path.dirname(log_file)
        try:
            os.makedirs(log_dir, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_file,
                maxBytes=_LOG_MAX_BYTES,
                backupCount=_LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            file_handler.setLevel(logging.INFO)
            file_handler.setFormatter(_SanitizedJSONFormatter())
            root.addHandler(file_handler)
        except OSError:
            # Data volume not mounted or read-only — skip file logging silently.
            pass

    # Quiet noisy libraries
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    quiet_http_client_logs()
    install_feed_token_redaction()
