"""Extract the author's reply from a parsed and bounded MIME message."""

from __future__ import annotations

import re
from dataclasses import dataclass
from email.message import Message

from specivo.core.mail_text import HtmlTextExtractor, normalize_html_text
from specivo.services.inbound_mail.mime_parts import iter_parts
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS

_BODY_TYPES = ("text/plain", "text/html")
_QUOTED_SUBJECT = re.compile(r"\[[A-Z0-9][A-Z0-9_-]*-[0-9]+\][ \t]+\S", re.ASCII)
_REPLY_FOOTER = "reply to this e-mail to add a comment."
_HEADER = re.compile(r"^([^:：]{1,32})[:：]")
_CC = frozenset({"cc", "копия", "สำเนาถึง", "抄送"})


@dataclass(frozen=True)
class QuotePatterns:
    attribution: re.Pattern[str]
    outlook_headers: tuple[frozenset[str], ...]
    original_message: str


def _patterns(attribution: str, original: str, *headers: str) -> QuotePatterns:
    return QuotePatterns(
        re.compile(attribution, re.IGNORECASE),
        tuple(frozenset(header.casefold().split("|")) for header in headers),
        original.casefold(),
    )


QUOTE_PATTERNS = {
    "en": _patterns(r"On .+ wrote\s*:", "Original Message", "From", "Sent|Date", "To", "Subject"),
    "es": _patterns(r"El .+ escribi[oó]\s*:", "Mensaje original", "De", "Enviado|Enviado el|Fecha", "Para", "Asunto"),
    "fr": _patterns(r"Le .+ (?:a écrit|écrit)\s*:", "Message d'origine", "De", "Envoyé|Date", "À", "Objet"),
    "ru": _patterns(
        r"(?:[Вв] .+|\d.+) (?:написал(?:а|\(а\))?|пишет)\s*:",
        "Исходное сообщение",
        "От",
        "Отправлено|Дата",
        "Кому",
        "Тема",
    ),
    "th": _patterns(r"เมื่อ.+เขียนว่า\s*[:：]", "ข้อความต้นฉบับ", "จาก", "ส่ง|ส่งเมื่อ", "ถึง", "เรื่อง|ชื่อเรื่อง"),
    "zh": _patterns(
        r"(?:在.+|\d.+)(?:写道|寫道)\s*[:：]", "原始邮件", "发件人|寄件者", "发送时间|寄件日期", "收件人", "主题|主旨"
    ),
}
_ORIGINAL_MESSAGES = frozenset(pattern.original_message for pattern in QUOTE_PATTERNS.values())


@dataclass(frozen=True)
class ReplyText:
    text: str
    truncated_quote: bool


@dataclass(frozen=True)
class _Quote:
    start: int
    prefixed_from: int | None = None


def _decode(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError, UnicodeError:
        return payload.decode("utf-8", errors="replace")


def _choose_body(mail: Message) -> tuple[str, bool]:
    html = None
    for part in iter_parts(mail, body_only=True):
        content_type = part.get_content_type()
        if content_type not in _BODY_TYPES or part.get_content_disposition() == "attachment" or part.get_filename():
            continue
        if content_type == "text/plain":
            return _decode(part), False
        if html is None:
            html = part
    return (_decode(html), True) if html is not None else ("", False)


def _attribution(text: str) -> bool:
    # Date-and-sender introductions are short. Avoid scanning long prose with each locale's regex.
    return len(text) <= 512 and any(pattern.attribution.fullmatch(text) for pattern in QUOTE_PATTERNS.values())


def _outlook_headers(lines: list[str], start: int) -> bool:
    labels = []
    for line in lines[start : start + 5]:
        if (match := _HEADER.match(line.strip())) is None:
            break
        name = match[1].strip().casefold()
        if name not in _CC:
            labels.append(name)
    return any(
        len(labels) >= 4
        and all(label in allowed for label, allowed in zip(labels, pattern.outlook_headers, strict=False))
        for pattern in QUOTE_PATTERNS.values()
    )


def _notification_or_separator(line: str) -> bool:
    return (
        line.casefold() == _REPLY_FOOTER
        or _QUOTED_SUBJECT.match(line) is not None
        or (line.startswith("-----") and line.endswith("-----") and line[5:-5].casefold() in _ORIGINAL_MESSAGES)
    )


def _quote_boundary(lines: list[str]) -> _Quote | None:
    for index, line in enumerate(lines):
        line = line.strip()
        if line.startswith(">"):
            return _Quote(index, index)
        if _notification_or_separator(line) or (_HEADER.match(line) and _outlook_headers(lines, index)):
            return _Quote(index)
        if _attribution(line):
            return _Quote(index, index + 1)
        if line and index + 1 < len(lines) and _attribution(f"{line} {lines[index + 1].strip()}"):
            return _Quote(index, index + 2)
    return None


def _has_inline_reply(lines: list[str], quote: _Quote | None) -> bool:
    if quote is None or quote.prefixed_from is None:
        return False
    seen_prefix = False
    for line in lines[quote.prefixed_from :]:
        if line.startswith("-- ") and line.rstrip() == "--":
            return False
        line = line.strip()
        if line.startswith(">"):
            seen_prefix = True
        elif line:
            return seen_prefix
    return False


def _without_signature(lines: list[str]) -> list[str]:
    for index, line in enumerate(lines):
        if line == "-- ":
            return lines[:index]
    return lines


_SEPARATOR_BORDER = re.compile(r"(?:^|;)\s*border-top\s*:[^;]*#(?:e1e1e1|b5c4df)\b", re.IGNORECASE)
_WEB_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def _html_quote_type(tag: str, attributes: dict[str, str | None]) -> str | None:
    if tag == "blockquote":
        return "container"
    if tag != "div":
        return None
    element_id = (attributes.get("id") or "").casefold()
    if element_id in {"divrplyfwdmsg", "appendonsend"} or _SEPARATOR_BORDER.search(attributes.get("style") or ""):
        return "tail"
    if "gmail_quote" in (attributes.get("class") or "").casefold().split():
        return "container"
    return None


class _ReplyHtmlExtractor(HtmlTextExtractor):
    """Reuse the outgoing text conversion while tracking where the quoted HTML starts and ends."""

    def __init__(self) -> None:
        super().__init__()
        self.quote_start: int | None = None
        self._after_quote: list[str] = []
        self._quote_tag: str | None = None
        self._quote_depth = 0
        self._quote_is_tail = False
        self._link: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._skipping:
            self._start_visible_tag(tag, dict(attrs))
        super().handle_starttag(tag, attrs)
        if self._after_quote_is_visible and tag in self._BLOCKS:
            self._after_quote.append("\n")

    def _start_visible_tag(self, tag: str, attributes: dict[str, str | None]) -> None:
        if self._quote_tag:
            if tag == self._quote_tag:
                self._quote_depth += 1
        elif quote_type := _html_quote_type(tag, attributes):
            if self.quote_start is None:
                self.quote_start = len(self.parts)
            self._quote_tag = tag
            self._quote_depth = 1
            self._quote_is_tail = quote_type == "tail"
        if tag == "a":
            href = attributes.get("href") or ""
            self._link = href if _WEB_URL.fullmatch(href) else None

    def handle_endtag(self, tag: str) -> None:
        if not self._skipping:
            if tag == "a" and self._link is not None:
                self.parts.append(f" ({self._link})")
                self._link = None
            if tag == self._quote_tag and not self._quote_is_tail:
                self._quote_depth -= 1
                if self._quote_depth == 0:
                    self._quote_tag = None
        super().handle_endtag(tag)
        if self._after_quote_is_visible and tag in self._BLOCKS:
            self._after_quote.append("\n")

    @property
    def _after_quote_is_visible(self) -> bool:
        return self.quote_start is not None and not (self._skipping or self._quote_tag)

    def handle_data(self, data: str) -> None:
        if self._after_quote_is_visible:
            self._after_quote.append(data)
        super().handle_data(data)

    def result(self) -> tuple[str, bool, bool]:
        suffix = _without_signature("".join(self._after_quote).splitlines())
        inline = any(line.strip() and not line.lstrip().startswith(">") for line in suffix)
        cut = self.quote_start is not None and not inline
        parts = self.parts[: self.quote_start] if cut else self.parts
        return normalize_html_text(parts, keep_signature_delimiter=True), cut, inline


def _html_body(body: str) -> tuple[str, bool, bool]:
    parser = _ReplyHtmlExtractor()
    try:
        parser.feed(body)
        parser.close()
    except AssertionError, ValueError:
        # The stdlib rejects some malformed declarations. Use only text parsed so far.
        pass
    return parser.result()


def extract_reply(mail: Message) -> ReplyText:
    """Strip a quoted tail and standard signature, preserving interleaved and bottom-posted replies."""
    body, is_html = _choose_body(mail)
    body = body.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text, html_cut, html_inline = _html_body(body) if is_html else (body, False, False)
    lines = text.split("\n")
    quote = None if html_inline else _quote_boundary(lines)
    plain_cut = quote is not None and not _has_inline_reply(lines, quote)
    if plain_cut and quote is not None:
        lines = lines[: quote.start]
    text = "\n".join(_without_signature(lines)).strip()
    return ReplyText(text[:MAX_MARKDOWN_CHARS], truncated_quote=html_cut or plain_cut)
