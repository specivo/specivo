#!/usr/bin/env python3
"""Send the open issues of a GitHub repository to Specivo's issue mirror.

TEMPORARY: this script fills a gap until Specivo's connector runner can import
and poll GitHub issues by itself. It is removed when that ships.

GitHub's webhook reports only what happens from now on. This script lists the
open issues of a connected repository and sends each to the repository's
webhook URL in Specivo as if it had just been opened. Use it once, to bring in
the issues that are open already, or from cron, to catch up on webhooks that
never arrived. Running it again is safe: an issue is not created twice.

Needs Python 3.10 or later and nothing else, on any machine that reaches both
api.github.com and Specivo.

Environment:
  SPECIVO_HOOK_URL    the webhook URL of the repository in Specivo
  SPECIVO_REPLAY_KEY  the replay key, made in the "Mirror issues" panel. It
                      can create mirrored issues and nothing else. Do not use
                      the webhook secret here: that one can also sign pushes.
  GITHUB_TOKEN        optional; for a private repository, or for more than 60
                      requests an hour. It is sent to api.github.com only.

Limits:
  - Only open issues are sent. A closed one would arrive as new work.
  - The Specivo issue is dated on the day of the import. The reporter and the
    link to GitHub are kept.
  - Comments written before the import are not copied.
  - It only creates. Edits, closing and comments that Specivo missed on an
    issue it already mirrors are not caught up.
  - An issue that is closed on GitHub while the script runs can arrive as open.
  - Specivo creates 60 issues an hour per repository by default, so a run
    stops after --max-new. Run it again an hour later for the next ones.
  - Outgoing webhooks and live updates of the project fire as for any issue.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

GITHUB_API = "https://api.github.com"
PER_PAGE = 100
TIMEOUT_SECONDS = 30
#: Waits before the next try after a timeout, a lost connection or a 5xx.
RETRY_WAITS = (2, 5, 15)
#: How often one issue waits for Specivo's rate limit, and the longest single wait.
MAX_RATE_WAITS = 5
MAX_RATE_WAIT_SECONDS = 300

_NETWORK_ERRORS = (OSError, HTTPException)
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
_HOOK_PATH = re.compile(r"(/[^?#\s]*)?/hooks/github/[0-9a-fA-F-]{32,36}/")
_LABEL = re.compile(r"[A-Za-z0-9._-]{1,32}")
_SECRET = re.compile(r"[\x21-\x7e]+")
_AGE = re.compile(r"(\d{1,4})([dh])")
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;[^,]*\brel="next"')
_REDIRECTS = (301, 302, 303, 307, 308)
_SERVER_ERRORS = 500


class Stop(Exception):  # noqa: N818 - it ends the run, it is not always an error
    """End the run with this message."""


@dataclass(frozen=True)
class Answer:
    """An HTTP answer, whatever its status."""

    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        """The body as JSON; None when it is not JSON."""
        try:
            return json.loads(self.body)
        except ValueError:
            return None


class _NoRedirect(HTTPRedirectHandler):
    """A redirect is an answer, never followed: it could carry the token or the issues to another host."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


_OPENER = build_opener(_NoRedirect)


def http(url: str, headers: Mapping[str, str], body: bytes | None = None) -> Answer:
    """One request (POST with a *body*); raises only when there is no answer."""
    request = Request(url, data=body, headers=dict(headers))  # noqa: S310 - callers check the address
    try:
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            return Answer(response.status, response.headers, response.read())
    except HTTPError as error:
        with error:
            return Answer(error.code, error.headers, error.read())


def with_retries(
    send: Callable[[], Answer], who: str, sleep: Callable[[float], None], waits: tuple[int, ...] = RETRY_WAITS
) -> Answer:
    """The first answer below 500, trying again after *waits*; Stop when none came."""
    problem = ""
    for wait in (*waits, None):
        try:
            answer = send()
            if answer.status < _SERVER_ERRORS:
                return answer
            problem = f"answered {answer.status}"
        except _NETWORK_ERRORS as error:
            # What went wrong below: a name that is not found, a certificate that is not trusted.
            problem = f"did not answer ({plain(getattr(error, 'reason', None) or type(error).__name__)})"
        if wait is not None:
            sleep(wait)
    raise Stop(f"{who} {problem}, also after {len(waits)} more tries. Once it answers, run the script again to go on.")


def plain(text: Any, limit: int = 100) -> str:
    """Text from outside, safe to print: one line, no control characters."""
    return "".join(char if char.isprintable() else " " for char in str(text or ""))[:limit]


# ---- GitHub ----


class GitHub:
    """Reads one repository and its open issues."""

    def __init__(self, repository: str, token: str | None, *, api: str, sleep: Callable[[float], None]) -> None:
        self.repository = repository
        self.api = api
        self._sleep = sleep
        self._headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "replay-github-issues",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        self._has_token = bool(token)

    def _get(self, url: str) -> Answer:
        if not url.startswith(self.api + "/"):
            raise Stop("GitHub named an address outside its API; nothing more was read.")
        return with_retries(lambda: http(url, self._headers), "GitHub", self._sleep)

    def about(self) -> dict[str, Any]:
        """What the payloads say about the repository: its id, name and whether it is private."""
        answer = self._get(f"{self.api}/repos/{self.repository}")
        if answer.status in _REDIRECTS:
            raise Stop(self._renamed(answer))
        found = self._checked(answer)
        if not isinstance(found, dict) or not found.get("id") or not found.get("full_name"):
            raise Stop("GitHub's answer does not describe a repository.")
        return {"id": found["id"], "full_name": found["full_name"], "private": bool(found.get("private"))}

    def _renamed(self, answer: Answer) -> str:
        """The new name, asked for at the address GitHub gives, which must be its own API."""
        target = answer.headers.get("Location") or ""
        name = None
        if target.startswith(self.api + "/"):
            found = self._get(target).json()
            name = found.get("full_name") if isinstance(found, dict) else None
        if not name:
            return f"{self.repository} was renamed or moved on GitHub. Find its new name and use that."
        return (
            f"{self.repository} is now called {plain(name)} on GitHub. Save the new name in the repository's settings "
            f"in Specivo, then run the script with {plain(name)}."
        )

    def open_issues(self, since: datetime | None) -> Iterator[dict[str, Any]]:
        """The open issues, oldest first, without pull requests; only those created at or after *since*."""
        query = {"state": "open", "sort": "created", "direction": "asc", "per_page": str(PER_PAGE)}
        if since is not None:
            # GitHub's "since" is about the last update, so it only makes the list shorter.
            query["since"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        url: str | None = f"{self.api}/repos/{self.repository}/issues?{urlencode(query)}"
        while url:
            answer = self._get(url)
            page = self._checked(answer)
            if not isinstance(page, list):
                raise Stop("GitHub's answer is not a list of issues.")
            for issue in page:
                if isinstance(issue, dict) and "pull_request" not in issue and _created_since(issue, since):
                    yield issue
            following = _NEXT_LINK.search(answer.headers.get("Link") or "")
            url = following.group(1) if following else None

    def _checked(self, answer: Answer) -> Any:
        if answer.status == 200:
            return answer.json()
        headers = answer.headers
        limited = headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After")
        if answer.status == 429 or (answer.status == 403 and (limited or b"rate limit" in answer.body.lower())):
            raise Stop(self._rate_limited(headers))
        if answer.status == 401:
            raise Stop("GitHub refused GITHUB_TOKEN (401). Check that it is valid and has not expired.")
        if answer.status in (403, 404):
            advice = "GITHUB_TOKEN needs read access to its issues" if self._has_token else "set GITHUB_TOKEN"
            raise Stop(
                f"GitHub does not show the issues of {self.repository} ({answer.status}). "
                f"Check the name; if the repository is private, {advice}."
            )
        raise Stop(f"GitHub answered {answer.status}; the issues could not be read.")

    def _rate_limited(self, headers: Mapping[str, str]) -> str:
        reset = headers.get("X-RateLimit-Reset") or ""
        when = ""
        if reset.isascii() and reset.isdigit() and len(reset) <= 10:
            when = f" It opens again at {datetime.fromtimestamp(int(reset), timezone.utc):%H:%M} UTC."
        advice = "" if self._has_token else " With GITHUB_TOKEN set, GitHub allows far more requests."
        return f"GitHub's request limit is reached.{when}{advice}"


def _created_since(issue: dict[str, Any], since: datetime | None) -> bool:
    if since is None:
        return True
    try:
        created = datetime.strptime(str(issue.get("created_at")), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return created.replace(tzinfo=timezone.utc) >= since


# ---- Specivo ----


class Specivo:
    """Sends signed deliveries to one webhook URL."""

    def __init__(self, hook_url: str, key: str, *, label: str, sleep: Callable[[float], None]) -> None:
        self._url = hook_url
        self._key = key.encode()
        self._label = label
        self._sleep = sleep

    def send(self, issue: dict[str, Any], repository: dict[str, Any]) -> str:
        """Tell Specivo of *issue*: ``accepted``, ``duplicate`` or ``too_large``; Stop on any other answer."""
        body = json.dumps({"action": "opened", "issue": issue, "repository": repository}).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "replay-github-issues",
            "X-GitHub-Event": "issues",
            # The same on every run, so Specivo knows an issue it has had.
            "X-GitHub-Delivery": f"replay-{self._label}-{issue['id']}",
            "X-Hub-Signature-256": "sha256=" + hmac.new(self._key, body, hashlib.sha256).hexdigest(),
        }
        return self._outcome(self._post(headers, body))

    def _post(self, headers: dict[str, str], body: bytes) -> Answer:
        for tries_left in reversed(range(MAX_RATE_WAITS)):
            answer = with_retries(lambda: http(self._url, headers, body), "Specivo", self._sleep)
            if answer.status != 429:
                return answer
            if tries_left:
                self._sleep(_retry_after(answer.headers))
        raise Stop(
            "Specivo takes no more for now (429): too many new issues wait there already, or too many requests came. "
            "Run the script again in an hour."
        )

    def _outcome(self, answer: Answer) -> str:
        if answer.status == 413:
            return "too_large"
        said = answer.json()
        status = said.get("status") if isinstance(said, dict) else None
        if answer.status == 202 and status == "accepted":
            return "accepted"
        if answer.status == 200 and status == "duplicate":
            return "duplicate"
        raise Stop(self._advice(answer, status))

    def _advice(self, answer: Answer, status: Any) -> str:
        if answer.status == 200 and status == "ignored":
            return (
                "Specivo ignored the issue. The repository's delivery log in Specivo says why. If mirroring is off, "
                "turn it on and run the script again. If the log names another repository, correct the webhook URL or "
                "the repository's name in Specivo, then run the script with a new --label, for example --label 2."
            )
        if answer.status == 401:
            return (
                "Specivo refused the signature (401). Check SPECIVO_REPLAY_KEY. If the key is lost, make a new one in "
                'the repository\'s "Mirror issues" panel.'
            )
        if answer.status == 404:
            return (
                "Specivo does not know this webhook URL (404). Check SPECIVO_HOOK_URL, and that the repository "
                "integration is not disabled."
            )
        if answer.status in _REDIRECTS:
            target = plain((answer.headers.get("Location") or "").split("?")[0], 300)
            return f"The webhook URL answers with a redirect to {target}. Set SPECIVO_HOOK_URL to the final address."
        return f"Specivo gave an answer this script does not know ({answer.status}). Is SPECIVO_HOOK_URL right?"


def _retry_after(headers: Mapping[str, str]) -> int:
    value = (headers.get("Retry-After") or "").strip()
    seconds = int(value) if value.isascii() and value.isdigit() and len(value) < 6 else 60
    return min(max(seconds, 1), MAX_RATE_WAIT_SECONDS)


# ---- The run ----


@dataclass
class Counts:
    accepted: int = 0
    duplicate: int = 0
    too_large: int = 0

    def __str__(self) -> str:
        large = f", {self.too_large} too large" if self.too_large else ""
        return f"{self.accepted} sent, {self.duplicate} known already{large}"


def replay(
    options: argparse.Namespace,
    github: GitHub,
    specivo: Specivo,
    counts: Counts,
    *,
    sleep: Callable[[float], None],
    say: Callable[[str], None],
) -> str:
    """Send the issues one by one, counting them in *counts*; returns the last line to print."""
    repository = github.about()
    sent = False
    # All of them first: one closed during the run would shift the pages, and one would be missed.
    for issue in list(github.open_issues(options.created_since)):
        if counts.accepted >= options.max_new:
            return f"{counts}. Stopped after {options.max_new} new ones; run the script again in an hour for the rest."
        if sent:
            sleep(60 / options.per_minute)
        sent = True
        outcome = specivo.send(issue, repository)
        setattr(counts, outcome, getattr(counts, outcome) + 1)
        name = f"{plain(repository['full_name'])}#{issue.get('number')}"
        if outcome == "accepted":
            say(f"{name} sent")
        elif outcome == "too_large":
            say(f"{name} is too large for Specivo (413) and was left out")
    ending = "Nothing new." if counts.accepted == 0 else "The delivery log in Specivo shows what became of them."
    return f"{counts}. {ending}"


def dry_run(options: argparse.Namespace, github: GitHub, say: Callable[[str], None]) -> str:
    """List the issues a run would look at; sends nothing to Specivo."""
    name = plain(github.about()["full_name"])
    count = 0
    for issue in github.open_issues(options.created_since):
        count += 1
        say(f"{name}#{issue.get('number')} {plain(issue.get('title'))}")
    return f"{count} open issues. Nothing was sent; Specivo was not asked which of them it has."


def _since(text: str) -> datetime:
    """``2026-12-24``, or an age: ``2d``, ``36h``."""
    age = _AGE.fullmatch(text)
    if age:
        amount = int(age.group(1))
        return datetime.now(timezone.utc) - (timedelta(days=amount) if age.group(2) == "d" else timedelta(hours=amount))
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("use a date such as 2026-12-24, or an age such as 2d or 36h") from None


def _between(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        if not (text.isascii() and text.isdigit() and len(text) < 7 and low <= int(text) <= high):
            raise argparse.ArgumentTypeError(f"use a number from {low} to {high}")
        return int(text)

    return parse


def _matching(pattern: re.Pattern[str], advice: str) -> Callable[[str], str]:
    def parse(text: str) -> str:
        if not pattern.fullmatch(text):
            raise argparse.ArgumentTypeError(advice)
        return text

    return parse


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument(
        "repository", type=_matching(_REPOSITORY, "use owner/name"), help="the repository on GitHub, as owner/name"
    )
    result.add_argument(
        "--created-since",
        type=_since,
        metavar="WHEN",
        help="only issues opened since a date (2026-12-24) or age (2d, 36h)",
    )
    result.add_argument(
        "--max-new", type=_between(1, 100_000), default=50, metavar="N", help="stop after N new issues (default 50)"
    )
    result.add_argument(
        "--per-minute", type=_between(1, 600), default=60, metavar="N", help="send at most N a minute (default 60)"
    )
    result.add_argument(
        "--label",
        type=_matching(_LABEL, "use up to 32 letters, digits, dots, dashes or underscores"),
        default="1",
        help="part of the delivery ids (default 1); a new one sends issues again that Specivo left out",
    )
    result.add_argument("--dry-run", action="store_true", help="list the issues and send nothing")
    return result


def _secret(env: Mapping[str, str], name: str) -> str | None:
    """A key or token from the environment; never repeated in a message."""
    value = env.get(name, "").strip()
    if value and not _SECRET.fullmatch(value):
        raise Stop(f"{name} holds characters that cannot be part of it. Set it again.")
    return value or None


def _hook(env: Mapping[str, str]) -> tuple[str, str]:
    """The checked webhook URL and the replay key."""
    url, key = env.get("SPECIVO_HOOK_URL", "").strip(), _secret(env, "SPECIVO_REPLAY_KEY")
    if not url or not key:
        raise Stop("Set SPECIVO_HOOK_URL and SPECIVO_REPLAY_KEY first; see --help.")
    url = url if url.endswith("/") else url + "/"
    try:
        parts = urlsplit(url)
        fine = parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc
    except ValueError:
        fine = False
    if not fine or not _HOOK_PATH.fullmatch(url[len(f"{parts.scheme}://{parts.netloc}") :]):
        raise Stop("SPECIVO_HOOK_URL is not a webhook URL such as https://specivo.example.com/hooks/github/<id>/.")
    return url, key


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    api: str = GITHUB_API,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the script; 0 when it did what was asked, 1 when it had to stop, 130 when interrupted."""
    options = parser().parse_args(argv)
    env = os.environ if env is None else env
    counts = Counts()
    try:
        github = GitHub(options.repository, _secret(env, "GITHUB_TOKEN"), api=api, sleep=sleep)
        if options.dry_run:
            print(dry_run(options, github, print))
            return 0
        url, key = _hook(env)
        specivo = Specivo(url, key, label=options.label, sleep=sleep)
        print(replay(options, github, specivo, counts, sleep=sleep, say=print))
        return 0
    except Stop as stop:
        print(f"Stopped: {stop} ({counts})", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"Interrupted ({counts}). Run the script again to go on.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
