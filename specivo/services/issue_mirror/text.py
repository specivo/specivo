"""What of an outsider's issue is kept, and how: subject, description, reporter and links.

A public repository lets anyone write text that ends up in the tracker. So:

- the title and the body go through :func:`~specivo.services.mention_text.neutralise_mentions`,
  so no ``@login`` reaches a Specivo user (``@here`` and ``@channel`` in the
  title included, which outgoing webhooks carry to chat);
- the subject is cut at 256 characters (GitHub's own limit); a title that is
  empty after trimming becomes "GitHub issue #<n>";
- the body is cut at the instance's Markdown limit, with a note and the
  GitHub link;
- the issue link and the reporter's profile link are built from the
  integration's host, never taken from the payload; a payload ``html_url``
  that differs is dropped;
- the reporter's login is kept only if it looks like a GitHub login
  (``^[A-Za-z0-9-]{1,39}$``, a bot without its ``[bot]`` suffix), else
  ``unknown``, and is never written into the body;
- nothing is parsed as a command.

A comment (:func:`comment`) gets the treatment of a body.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from specivo.core.constants import ISSUE_MIRROR_SUBJECT_MAX_CHARS
from specivo.core.i18n import gettext as _
from specivo.hooks.providers import ForgeIssueCommentEvent, ForgeIssueEvent, provider_label
from specivo.hooks.repo_url import parse_repo_address
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS
from specivo.services.mention_text import neutralise_mentions

_LOGIN = re.compile(r"[A-Za-z0-9-]{1,39}")
_BOT_SUFFIX = "[bot]"
UNKNOWN_REPORTER = "unknown"


def safe_login(login: str | None, *, is_bot: bool = False) -> str:
    """The login as shown and stored, or ``unknown`` when it does not look like a GitHub login."""
    value = login or ""
    if is_bot or value.endswith(_BOT_SUFFIX):
        value = value.removesuffix(_BOT_SUFFIX)
    return value if _LOGIN.fullmatch(value) else UNKNOWN_REPORTER


def mirror_host(provider: str, repo_url: str) -> str | None:
    """The lower-cased host of the integration's repository URL; None when it does not read as one."""
    address = parse_repo_address(repo_url, provider)
    return address.host.lower() if address is not None else None


def issue_url(host: str, repo_full_name: str, number: int) -> str:
    """``https://<host>/<owner>/<repo>/issues/<number>``, built, never from the payload."""
    return f"https://{host}/{repo_full_name}/issues/{int(number)}"


def profile_url(host: str, login: str | None) -> str | None:
    """``https://<host>/<login>`` for a login :func:`safe_login` kept; None for ``unknown``."""
    if not login or login == UNKNOWN_REPORTER or not _LOGIN.fullmatch(login):
        return None
    return f"https://{host}/{login}"


#: Characters of a visible class that render as nothing: the Hangul fillers and the blank Braille pattern.
_BLANK_LETTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")


def _shows(char: str) -> bool:
    return unicodedata.category(char)[0] not in "CZM" and char not in _BLANK_LETTERS


def subject(event: ForgeIssueEvent, provider: str) -> str:
    """The issue's subject: the title neutralised and cut, or "GitHub issue #<n>" for a blank one.

    A title is blank when nothing in it shows: only spaces, control, format
    and combining characters (zero-width, bidi marks, variation selectors)
    and the fillers that render as nothing (:data:`_BLANK_LETTERS`).
    """
    title = " ".join(event.title.split())
    if not any(_shows(char) for char in title):
        return _("{provider} issue #{number}").format(provider=provider_label(provider), number=event.number)
    return neutralise_mentions(title)[:ISSUE_MIRROR_SUBJECT_MAX_CHARS]


def description(event: ForgeIssueEvent, url: str, provider: str) -> str | None:
    """The issue's description: the body neutralised, cut at the Markdown limit with a note; None when empty."""
    body = event.body.strip()
    if not body:
        return None
    note = _("*The text was cut here; the whole issue is on {provider}: {url}*")
    return _cut(neutralise_mentions(body), note.format(provider=provider_label(provider), url=url))


def _cut(text: str, note: str) -> str:
    """*text*, cut at the Markdown limit with *note* under it when it is longer."""
    if len(text) <= MAX_MARKDOWN_CHARS:
        return text
    note = f"\n\n{note}"
    return text[: MAX_MARKDOWN_CHARS - len(note)] + note


def comment_url(host: str, repo_full_name: str, number: int, comment_id: str) -> str:
    """The comment's address on its issue, built like :func:`issue_url`."""
    return f"{issue_url(host, repo_full_name, number)}#issuecomment-{int(comment_id)}"


def comment(event: ForgeIssueCommentEvent, body: str, url: str, provider: str) -> str:
    """The Specivo comment that copies *event* with the text *body*.

    Its first line, written by Specivo, says who wrote it on the forge and
    links there; the body below it gets the treatment of a description.
    """
    login = safe_login(event.author_login, is_bot=event.author_is_bot)
    if login == UNKNOWN_REPORTER:
        login = _("Someone")
    names = {"login": login, "provider": provider_label(provider), "url": url}
    first = _("**{login}** wrote [on {provider}]({url}):").format(**names)
    cut = _("*The text was cut here; the whole comment is on {provider}: {url}*").format(**names)
    return _cut(f"{first}\n\n{neutralise_mentions(body.strip())}".rstrip(), cut)


@dataclass(frozen=True, slots=True)
class MirrorFacts:
    """What the link row keeps of the forge issue."""

    host: str
    url: str
    reporter_login: str
    reporter_association: str | None
    url_differed: bool


def facts(event: ForgeIssueEvent, host: str, repo_full_name: str) -> MirrorFacts:
    """The link row's values; ``url_differed`` when the payload's ``html_url`` was not the built link."""
    url = issue_url(host, repo_full_name, event.number)
    association = (event.reporter_association or "")[:40] or None
    return MirrorFacts(
        host=host,
        url=url,
        reporter_login=safe_login(event.reporter_login, is_bot=event.reporter_is_bot),
        reporter_association=association if association and association.isalpha() else None,
        url_differed=bool(event.html_url) and event.html_url.rstrip("/").lower() != url.lower(),
    )
